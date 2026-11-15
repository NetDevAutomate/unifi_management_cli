"""``apply_port_plan``: the one controller write reachable from this package.

Decided by the 2026-11-15 council (trunk_port ``docs/council/2026-11-15-mcp-write-policy``)
and recorded in issue 019: authority attaches to a stored plan, not to tool arguments, and
the server itself asks the human. The gates run in this order, and nothing is sent to the
controller until every one has passed:

1. the plan exists and has not been used (``PLAN_NOT_FOUND``, ``PLAN_ALREADY_USED``)
2. a held port needs ``allow_held`` on the plan (``HELD_CONFIG_BLOCKED``)
3. the human confirms through the :class:`Confirmer` the caller supplies: MCP elicitation
   or a terminal prompt (``ELICITATION_UNAVAILABLE`` when the host cannot ask,
   ``APPLY_DECLINED``); the refusal names the CLI command that applies the same plan
4. the device's ``port_overrides`` still match the plan's fingerprint (``PLAN_STALE``)

Then, on a **fresh client built with explicit credentials** (so it can never be the MCP
server's shared read-only client; C1): optional ``POST rest/portconf`` for a new profile,
``PUT rest/device/{id}`` with the whole merged array, a re-read, and a field-level verify
(``VERIFY_FAILED``). Every attempt appends one JSON line to the write audit; the plan's
status records the outcome; a rollback plan is saved on success.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from loguru import logger
from pathlib import Path
from typing import Any, Protocol, cast
from unifi_mapper.core.utils.auth import get_credentials
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.ports.overrides import fingerprint
from unifi_mapper.ports.plan import PlanStatus, PortChangePlan, PortPlanStore
from unifi_mapper.ports.profiles import NEW_PROFILE_PLACEHOLDER


PLAN_NOT_FOUND = 'PLAN_NOT_FOUND'
PLAN_ALREADY_USED = 'PLAN_ALREADY_USED'
HELD_CONFIG_BLOCKED = 'HELD_CONFIG_BLOCKED'
ELICITATION_UNAVAILABLE = 'ELICITATION_UNAVAILABLE'
APPLY_DECLINED = 'APPLY_DECLINED'
PLAN_STALE = 'PLAN_STALE'
VERIFY_FAILED = 'VERIFY_FAILED'
_REFUSAL_CODES = frozenset({PLAN_STALE, VERIFY_FAILED})

DEFAULT_AUDIT_PATH = Path('~/.local/state/unifi_management_cli/port-writes.jsonl').expanduser()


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
        'held': plan.held,
        'diff': plan.diff(),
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
        ``cli_rollback`` and ``requests`` (the writes sent, as ``[method, path]``).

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
            suggestion='Make a new plan with plan_port_change.',
        )
    if plan.held and not plan.allow_held:
        raise ToolError(
            f'Port {plan.port_idx} on {plan.switch_name} is held (UNIFI_HELD_PORTS)',
            HELD_CONFIG_BLOCKED,
            suggestion='If the operator agrees, plan again with allow_held=true.',
        )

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

    audit = _Audit(audit_path or DEFAULT_AUDIT_PATH, plan)
    factory = client_factory or default_write_client
    made = factory()
    client = await made if isinstance(made, Awaitable) else made
    try:
        async with client:
            device = await client.get_device(plan.switch_id)
            current = cast(list[dict[str, Any]], (device or {}).get('port_overrides') or [])
            if device is None or fingerprint(current) != plan.baseline_fingerprint:
                store.mark(plan, PlanStatus.SUPERSEDED)
                audit.write('stale')
                raise ToolError(
                    f'{plan.switch_name} port overrides changed since the plan was made',
                    PLAN_STALE,
                    suggestion='Plan again with plan_port_change and review the new diff.',
                )

            profile_id = plan.profile.existing_id
            created = False
            after = [dict(e) for e in plan.after_overrides]
            if plan.profile.creates:
                path = client.build_path('rest/portconf')
                response = await client.post(path, plan.profile.create)
                audit.requests.append(['POST', path])
                profile_id = _created_id(response)
                created = True
                for entry in after:
                    if entry.get('portconf_id') == NEW_PROFILE_PLACEHOLDER:
                        entry['portconf_id'] = profile_id

            body: dict[str, Any] = {
                '_id': device.get('_id'),
                'mac': device.get('mac'),
                'port_overrides': after,
            }
            for key in ('config_version', 'cfgversion', 'config_revision'):
                if key in device:
                    body[key] = device[key]
            device_path = client.build_path(f'rest/device/{plan.switch_id}')
            await client.put(device_path, body)
            audit.requests.append(['PUT', device_path])

            reread = await client.get_device(plan.switch_id)
            got = cast(list[dict[str, Any]], (reread or {}).get('port_overrides') or [])
            if not _same_overrides(got, after):
                store.mark(plan, PlanStatus.FAILED)
                audit.write('verify_failed', expected=after, got=got)
                raise ToolError(
                    'The controller accepted the write but the re-read does not match the plan',
                    VERIFY_FAILED,
                    suggestion='Inspect the port with inspect_switch_port before retrying.',
                )
    except ToolError as exc:
        if exc.error_code in _REFUSAL_CODES:
            raise  # already recorded by the gate that raised it
        store.mark(plan, PlanStatus.FAILED)
        audit.write('error', error=exc.error_code)
        raise
    except Exception as exc:
        store.mark(plan, PlanStatus.FAILED)
        audit.write('error', error=type(exc).__name__)
        raise

    applied = store.mark(plan, PlanStatus.APPLIED)
    rollback = applied.rollback_plan()
    store.save(rollback)
    audit.write('applied', profile_id=profile_id, rollback_plan_id=rollback.id)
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
    }


def _created_id(response: Any) -> str:
    """The ``_id`` of the profile a ``POST rest/portconf`` created."""
    data = response
    if isinstance(data, dict) and 'data' in data:
        data = data['data']
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict) and data.get('_id'):
        return str(data['_id'])
    raise ToolError('The controller created the profile but returned no id', VERIFY_FAILED)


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
