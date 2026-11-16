"""``apply_port_plan``: the one controller write reachable from this package.

Decided by the 2026-11-15 council (trunk_port ``docs/council/2026-11-15-mcp-write-policy``)
and recorded in issue 019: authority attaches to a stored plan, not to tool arguments, and
the server itself asks the human. The gates run in this order, and nothing is sent to the
controller until every one has passed:

1. the plan exists and has not been used (``PLAN_NOT_FOUND``, ``PLAN_ALREADY_USED``), and
   this apply **claims** it (``PortPlanStore.claim``: an atomic lock file and
   ``status: applying``) before anything else, so a second apply of the same plan, from
   another agent session or the CLI, is refused with ``PLAN_ALREADY_USED`` while the first
   is still waiting on the human (council 2026-11-15, Q1.4)
2. a held port needs ``allow_held`` on the plan (``HELD_CONFIG_BLOCKED``)
3. the human confirms through the :class:`Confirmer` the caller supplies: MCP elicitation
   or a terminal prompt (``ELICITATION_UNAVAILABLE`` when the host cannot ask,
   ``APPLY_DECLINED``); the refusal names the CLI command that applies the same plan
4. the device's ``port_overrides`` still match the plan's fingerprint (``PLAN_STALE``)

A refusal at gate 2 or 3 releases the claim (``status: planned``, lock removed), so the plan
stays usable from the CLI as the refusal's suggestion promises; so does any exception the
confirmer raises, a cancelled task included. From the moment the write client is built the
plan is consumed whatever happens: ``superseded``, ``failed`` or ``applied``, and every
exception path (a controller error, a POST answered without an id,
``PROFILE_CREATE_UNVERIFIED``, a bug, a cancelled task, an interrupt) marks it ``failed``
with an audit line. No path leaves a plan ``applying`` with its lock behind.

Then, on a **fresh client built with explicit credentials** (so it can never be the MCP
server's shared read-only client; C1): optional ``POST rest/portconf`` for a new profile,
``PUT rest/device/{id}`` with the whole merged array, a re-read, and a field-level verify
(``VERIFY_FAILED``). Every attempt appends one JSON line to the write audit and the plan's
status records the outcome. The rollback plan is saved after the gates pass and before the
PUT (with a created profile's real id pinned in), so a write that lands but fails to verify
still has an undo; a controller error after a write is possible (the POST may have created
the profile, the PUT may have landed) and the audit line records which requests were sent.

A **lost PUT response** (council 2026-11-15, Q1.7): the request left, no answer came back
(a timeout, a dropped connection; ``UniFiClient`` reports these as ``CONTROLLER_UNREACHABLE``,
and anything that is not a ``ToolError`` is treated the same). The write may have landed. The
device is re-read once: if its overrides match the plan the write did land, the plan is
``applied`` and the result carries ``put_response_lost: true``; otherwise it is ``failed`` and
recorded as before. An HTTP error (``API_ERROR``) is a definite answer and is not re-read.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from loguru import logger
from pathlib import Path
from typing import Any, Protocol, cast
from unifi_mapper.core.utils.auth import get_credentials
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.ports.overrides import fingerprint
from unifi_mapper.ports.plan import (
    NEW_PROFILE_PLACEHOLDER,
    PlanStatus,
    PortChangePlan,
    PortPlanStore,
)


PLAN_NOT_FOUND = 'PLAN_NOT_FOUND'
PLAN_ALREADY_USED = 'PLAN_ALREADY_USED'
HELD_CONFIG_BLOCKED = 'HELD_CONFIG_BLOCKED'
ELICITATION_UNAVAILABLE = 'ELICITATION_UNAVAILABLE'
APPLY_DECLINED = 'APPLY_DECLINED'
PLAN_STALE = 'PLAN_STALE'
VERIFY_FAILED = 'VERIFY_FAILED'
#: ``POST rest/portconf`` answered without an ``_id``: a profile may exist that the apply
#: cannot name, and the port was not assigned. Distinct from ``VERIFY_FAILED`` (a PUT landed).
PROFILE_CREATE_UNVERIFIED = 'PROFILE_CREATE_UNVERIFIED'

DEFAULT_AUDIT_PATH = Path('~/.local/state/unifi_management_cli/port-writes.jsonl').expanduser()
#: Overrides the write audit file (a path; ``~`` expanded). Read per apply, like the plan dir.
AUDIT_PATH_ENV = 'UNIFI_PORT_WRITE_AUDIT'


def default_audit_path() -> Path:
    """The write audit file: ``UNIFI_PORT_WRITE_AUDIT`` when set and non-empty, else the default."""
    raw = os.environ.get(AUDIT_PATH_ENV, '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_AUDIT_PATH


class Decision(StrEnum):
    """What the human said when shown the plan (or that they could not be asked)."""

    ACCEPTED = 'accepted'
    DECLINED = 'declined'
    UNAVAILABLE = 'unavailable'


class Confirmer(Protocol):
    """Ask the human whether ``plan`` may be applied; ``summary`` is what to show them."""

    def __call__(self, plan: PortChangePlan, summary: dict[str, Any]) -> Awaitable[Decision]:
        """Return the human's decision for ``plan`` after showing them ``summary``."""
        ...


ClientFactory = Callable[[], UniFiClient | Awaitable[UniFiClient]]


async def default_write_client() -> UniFiClient:
    """A fresh client on explicit credentials: it never borrows the shared guarded one."""
    return UniFiClient(await get_credentials())


def confirmation_summary(plan: PortChangePlan) -> dict[str, Any]:
    """What the human must see before saying yes."""
    return {
        'plan_id': plan.id,
        'switch': plan.switch_name,
        'switch_mac': plan.switch_mac,
        'port': plan.port_idx,
        'profile': plan.profile_name,
        'creates_profile': plan.profile.creates,
        'carries': plan.carries.describe() if plan.carries else None,
        'held': plan.held,
        'diff': plan.diff(),
        'changes': plan.describe_diff(),
        'profile_names': plan.profile_names,
        'rollback': plan.cli_apply_command().replace(plan.id, '<rollback plan id>'),
        'notes': plan.notes,
    }


class _Audit:
    def __init__(self, path: Path, plan: PortChangePlan) -> None:
        self._path = path
        self._plan = plan
        self.requests: list[list[str]] = []

    def write(self, outcome: str, **extra: Any) -> None:
        record = {
            't': datetime.now(UTC).isoformat(),
            'plan_id': self._plan.id,
            'switch_mac': self._plan.switch_mac,
            'port': self._plan.port_idx,
            'requests': self.requests,
            'outcome': outcome,
            **extra,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(record) + '\n')
        except OSError as exc:  # the write happened; losing the log line must not hide that
            logger.warning('port write audit not written to {}: {}', self._path, exc)


async def apply_port_plan(
    plan_id: str,
    confirmer: Confirmer,
    *,
    store: PortPlanStore | None = None,
    client_factory: ClientFactory | None = None,
    audit_path: Path | None = None,
) -> dict[str, Any]:
    """Apply a stored plan after the gates in the module docstring pass.

    Returns:
        ``applied``, ``plan_id``, ``profile_id``, ``profile_created``, ``rollback_plan_id``,
        ``cli_rollback`` and ``requests`` (the writes sent, as ``[method, path]``). A plan
        whose diff is empty returns ``applied: False, noop: True`` with no requests and no
        rollback: the human is not asked and the controller is not written.

    Raises:
        ToolError: one of the refusal codes above, or a controller error.
    """
    store = store or PortPlanStore()
    try:
        plan = store.load(plan_id)
    except (FileNotFoundError, ValueError):
        raise ToolError(
            f'No plan {plan_id!r}',
            PLAN_NOT_FOUND,
            suggestion='plan_port_change writes a plan and returns its id.',
        ) from None
    if plan.status is not PlanStatus.PLANNED:
        raise ToolError(
            f'Plan {plan_id} is {plan.status.value}; a plan is applied at most once',
            PLAN_ALREADY_USED,
            suggestion=_used_suggestion(plan, store),
        )
    try:
        plan = store.claim(plan)
    except FileExistsError:
        raise ToolError(
            f'Plan {plan_id} is applying: another apply holds it',
            PLAN_ALREADY_USED,
            suggestion=_used_suggestion(
                plan.model_copy(update={'status': PlanStatus.APPLYING}), store
            ),
        ) from None

    try:
        if plan.held and not plan.allow_held:
            raise ToolError(
                f'Port {plan.port_idx} on {plan.switch_name} is held (UNIFI_HELD_PORTS)',
                HELD_CONFIG_BLOCKED,
                suggestion='If the operator agrees, plan again with allow_held=true.',
            )

        if not plan.diff():
            # Nothing to change. A whole-array PUT still provisions the switch (and can bounce
            # the port the operator is on), so a no-op plan is consumed without asking or
            # writing.
            store.mark(plan, PlanStatus.APPLIED)
            audit = _Audit(audit_path or default_audit_path(), plan)
            audit.write('noop')
            return {
                'applied': False,
                'noop': True,
                'plan_id': plan.id,
                'switch': plan.switch_name,
                'port': plan.port_idx,
                'profile_id': plan.profile.existing_id,
                'profile_name': plan.profile_name,
                'profile_created': False,
                'requests': [],
            }

        summary = confirmation_summary(plan)
        decision = await confirmer(plan, summary)
        if decision is Decision.UNAVAILABLE:
            raise ToolError(
                'This host cannot ask the human to confirm, so nothing was written',
                ELICITATION_UNAVAILABLE,
                suggestion=f'Apply the same plan from a terminal: {plan.cli_apply_command()}',
            )
        if decision is not Decision.ACCEPTED:
            raise ToolError(
                'The human declined; nothing was written',
                APPLY_DECLINED,
                suggestion=f'To apply later from a terminal: {plan.cli_apply_command()}',
            )
    except BaseException:
        # Nothing has been read from or sent to the controller: the plan is still good, so
        # give it back (the CLI command in the suggestion must work).
        store.release(plan)
        raise

    audit = _Audit(audit_path or default_audit_path(), plan)
    # Known as soon as they exist so an error after a write can report them (an orphan
    # profile, the undo for a PUT whose response was lost).
    profile_id: str | None = None
    created = False
    rollback: PortChangePlan | None = None
    put_response_lost = False
    # True once a gate below has written the plan's final status and audit line itself.
    settled = False
    try:
        factory = client_factory or default_write_client
        made = factory()
        client = await made if isinstance(made, Awaitable) else made
        async with client:
            device = await client.get_device(plan.switch_id)
            current = cast(list[dict[str, Any]], (device or {}).get('port_overrides') or [])
            if device is None or fingerprint(current) != plan.baseline_fingerprint:
                store.mark(plan, PlanStatus.SUPERSEDED)
                audit.write('stale')
                settled = True
                raise ToolError(
                    f'{plan.switch_name} port overrides changed since the plan was made',
                    PLAN_STALE,
                    suggestion='Plan again with plan_port_change and review the new diff.',
                )

            profile_id = plan.profile.existing_id
            after = [dict(e) for e in plan.after_overrides]
            if plan.profile.creates:
                path = client.build_path('rest/portconf')
                response = await client.post(path, plan.profile.create)
                audit.requests.append(['POST', path])
                profile_id = _created_id(response, plan.profile_name)
                created = True
                for entry in after:
                    if entry.get('portconf_id') == NEW_PROFILE_PLACEHOLDER:
                        entry['portconf_id'] = profile_id

            # The rollback is saved before the PUT, with the real profile id in place of the
            # placeholder, so a write that lands but fails to verify still has a usable undo.
            # Its fingerprint is the intended after-array: if the device ends up anywhere else
            # the rollback refuses with PLAN_STALE rather than guessing.
            pinned = plan.model_copy(update={'after_overrides': after})
            rollback = pinned.rollback_plan()
            store.save(rollback)

            body: dict[str, Any] = {
                '_id': device.get('_id'),
                'mac': device.get('mac'),
                'port_overrides': after,
            }
            for key in ('config_version', 'cfgversion', 'config_revision'):
                if key in device:
                    body[key] = device[key]
            device_path = client.build_path(f'rest/device/{plan.switch_id}')
            audit.requests.append(['PUT', device_path])
            try:
                await client.put(device_path, body)
            except Exception as exc:
                if not _response_lost(exc):
                    raise
                # The request left and no answer came back; the write may have landed. One
                # re-read decides: a device that matches the plan was written.
                reread = await client.get_device(plan.switch_id)
                got = cast(list[dict[str, Any]], (reread or {}).get('port_overrides') or [])
                if not _same_overrides(got, after):
                    raise
                put_response_lost = True
            else:
                reread = await client.get_device(plan.switch_id)
                got = cast(list[dict[str, Any]], (reread or {}).get('port_overrides') or [])
                if not _same_overrides(got, after):
                    store.mark(plan, PlanStatus.FAILED)
                    audit.write(
                        'verify_failed', expected=after, got=got, rollback_plan_id=rollback.id
                    )
                    settled = True
                    raise ToolError(
                        'The controller accepted the write but the re-read does not match '
                        'the plan',
                        VERIFY_FAILED,
                        suggestion='Inspect the port with inspect_switch_port before retrying.',
                    )
    except BaseException as exc:
        # Every way out of here, a controller error, a bug, a cancelled task or an
        # interrupt, leaves the plan `failed` with an audit line (unless the gate that raised
        # already settled it), so no plan is ever left `applying` with its lock behind.
        if not settled:
            store.mark(plan, PlanStatus.FAILED)
            code = exc.error_code if isinstance(exc, ToolError) else type(exc).__name__
            audit.write('error', error=code, **_after_write_facts(created, profile_id, rollback))
        raise

    assert rollback is not None  # saved before the PUT
    store.mark(plan, PlanStatus.APPLIED)
    extra: dict[str, Any] = {'put_response_lost': True} if put_response_lost else {}
    audit.write('applied', profile_id=profile_id, rollback_plan_id=rollback.id, **extra)
    return {
        'applied': True,
        'plan_id': plan.id,
        'switch': plan.switch_name,
        'port': plan.port_idx,
        'profile_id': profile_id,
        'profile_name': plan.profile_name,
        'profile_created': created,
        'rollback_plan_id': rollback.id,
        'cli_rollback': rollback.cli_apply_command(),
        'requests': audit.requests,
        **extra,
    }


def _response_lost(exc: BaseException) -> bool:
    """Whether a PUT failure means "no answer came back" rather than "the controller said no".

    ``UniFiClient`` turns every ``httpx.RequestError`` (timeouts, dropped connections) into
    ``CONTROLLER_UNREACHABLE``; an HTTP status or an API ``rc: error`` is ``API_ERROR``, a
    definite reply. Anything that is not a ``ToolError`` escaped the client's own handling
    and is treated as lost too.
    """
    if isinstance(exc, ToolError):
        return exc.error_code == ErrorCodes.CONTROLLER_UNREACHABLE
    return True


def _used_suggestion(plan: PortChangePlan, store: PortPlanStore) -> str:
    """What to do with a plan that is not ``planned``: a new plan, or judge a stuck claim."""
    if plan.status is PlanStatus.APPLYING:
        return (
            'Another apply of this plan is in progress (or died mid-apply). Wait for it; if '
            f'no apply is running, inspect the port, then remove {store.lock_path(plan.id)} '
            'and make a new plan with plan_port_change.'
        )
    return 'Make a new plan with plan_port_change.'


def _after_write_facts(
    created: bool, profile_id: str | None, rollback: PortChangePlan | None
) -> dict[str, Any]:
    """What an error record carries once requests have been sent.

    The profile the POST created (an orphan if the PUT then failed) and the rollback plan
    saved before the PUT (the undo if the PUT landed but its response was lost).
    """
    facts: dict[str, Any] = {}
    if created and profile_id:
        facts['created_profile_id'] = profile_id
    if rollback is not None:
        facts['rollback_plan_id'] = rollback.id
    return facts


def _created_id(response: Any, profile_name: str) -> str:
    """The ``_id`` of the profile a ``POST rest/portconf`` created.

    Raises:
        ToolError: ``PROFILE_CREATE_UNVERIFIED`` when the answer carries no id. The caller's
            handler marks the plan failed and audits the POST; the port is never assigned a
            profile the apply cannot name.
    """
    data = response
    if isinstance(data, dict) and 'data' in data:
        data = data['data']
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict) and data.get('_id'):
        return str(data['_id'])
    raise ToolError(
        f'The controller answered the profile POST for {profile_name!r} without an id; the '
        'port was not changed',
        PROFILE_CREATE_UNVERIFIED,
        suggestion=(
            f'list_port_profiles shows whether a profile named {profile_name!r} now exists '
            '(delete it in the UI, or plan again: the planner reuses it by name).'
        ),
    )


def _same_overrides(got: list[dict[str, Any]], expected: list[dict[str, Any]]) -> bool:
    """Field-level equality per port for the keys the plan set; the controller may add keys."""
    got_by = {e.get('port_idx'): e for e in got}
    for entry in expected:
        actual = got_by.get(entry.get('port_idx'))
        if actual is None:
            return False
        if any(actual.get(k) != v for k, v in entry.items()):
            return False
    return True
