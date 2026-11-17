"""``apply_phase`` and ``rollback_phase``: the migration's only controller writes.

The gates run in this order, and nothing is sent until every one has passed:

1. the plan is claimed (``PLAN_BUSY`` when another run holds it);
2. the phase has no ``blocked`` step (``PLAN_BLOCKED``), every earlier phase is done and its
   ``post-<phase>`` check passed (``PHASE_GATE``), and no later phase has run;
3. ``--yes`` is refused for the cutover (``YES_REFUSED``): the outage needs a human answer;
4. the human sees every step of the phase, manual checklist items included, and answers
   once (``APPLY_DECLINED``, or ``CONFIRMATION_UNAVAILABLE`` when nothing can ask).

Then, on a **fresh client built with explicit credentials** (never the shared read-only
one), each pending step in order: re-read the object; if it already holds the step's
``after`` the step is done without a write; if it does not hold ``before`` the run stops with
``STEP_STALE``; otherwise send the write, re-read, and stop with ``STEP_VERIFY_FAILED`` unless
the ``after`` fields are there. The target network's id is resolved by name and VLAN id when a
step names ``$target_id`` (``TARGET_AMBIGUOUS`` / ``TARGET_NOT_FOUND``). The plan is saved after
every step and every write is one line in the migration's audit file. The run stops at the
first failure; a later run resumes at the failed step. ``park-source`` and ``promote-target``
are adjacent in the plan, so nothing runs between them, and the seconds between their two
acknowledged writes (the inform gap: the gateway address is absent) are recorded.

``rollback_phase`` runs the inverses of the phase's done steps in reverse order with the same
discipline and its own confirmation. A step that failed after its write was sent is undone too
if the write landed; one whose object already holds the original fields is marked rolled back
without a write. Rolling back a phase drops its ``post-<phase>`` check, so the next apply
needs a fresh one.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from loguru import logger
from pathlib import Path
from pydantic import BaseModel, Field
from typing import Any, Literal, Protocol, cast
from unifi_mapper.core.utils.auth import get_credentials
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.migrate.plan import (
    PHASES,
    TARGET_ID,
    MigrationPlan,
    Phase,
    Step,
    StepStatus,
    check_after,
    now,
    object_matches,
    overrides_match,
    resolve_symbols,
    uses_target,
)
from unifi_mapper.migrate.spec import ResolvedSpec
from unifi_mapper.migrate.store import MigrationPlanStore
from unifi_mapper.ports.apply import Decision
from unifi_mapper.ports.overrides import merge_port_override


PLAN_NOT_FOUND = 'PLAN_NOT_FOUND'
PLAN_BUSY = 'PLAN_BUSY'
PLAN_BLOCKED = 'PLAN_BLOCKED'
PLAN_CORRUPT = 'PLAN_CORRUPT'
PHASE_GATE = 'PHASE_GATE'
YES_REFUSED = 'YES_REFUSED'
APPLY_DECLINED = 'APPLY_DECLINED'
CONFIRMATION_UNAVAILABLE = 'CONFIRMATION_UNAVAILABLE'
STEP_STALE = 'STEP_STALE'
STEP_VERIFY_FAILED = 'STEP_VERIFY_FAILED'
TARGET_AMBIGUOUS = 'TARGET_AMBIGUOUS'
TARGET_NOT_FOUND = 'TARGET_NOT_FOUND'

Action = Literal['apply', 'rollback']
ClientFactory = Callable[[], UniFiClient | Awaitable[UniFiClient]]
_DEVICE_VERSION_KEYS = ('config_version', 'cfgversion', 'config_revision')


class Confirmer(Protocol):
    """Ask the human, once, whether ``steps`` of ``phase`` may run (``action``)."""

    def __call__(
        self, plan: MigrationPlan, phase: Phase, steps: list[Step], action: Action
    ) -> Awaitable[Decision]:
        """Return the human's decision after showing them the steps."""
        ...


async def default_write_client() -> UniFiClient:
    """A fresh client on explicit credentials: it never borrows the shared guarded one."""
    return UniFiClient(await get_credentials())


class PhaseResult(BaseModel):
    """What one apply or rollback did."""

    plan_id: str
    phase: Phase
    action: Action
    ok: bool = True
    noop: bool = False
    done: list[str] = Field(default_factory=list, description='step ids written and verified')
    unchanged: list[str] = Field(default_factory=list, description='already as planned')
    manual: list[str] = Field(default_factory=list)
    failed_step: str | None = None
    error_code: str | None = None
    error: str | None = None
    inform_gap_s: float | None = None
    requests: list[list[str]] = Field(default_factory=list)


class StepFailed(Exception):
    """A step stopped the run: the code and a one-line reason."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the code for the result."""
        super().__init__(message)
        self.code = code


class _Audit:
    def __init__(self, path: Path, plan: MigrationPlan, phase: Phase, action: Action) -> None:
        self._path, self._plan, self._phase, self._action = path, plan, phase, action

    def write(self, step: Step | None, outcome: str, **extra: Any) -> None:
        record: dict[str, Any] = {
            't': datetime.now(UTC).isoformat(),
            'plan_id': self._plan.id,
            'phase': self._phase.value,
            'action': self._action,
            'step': step.id if step else None,
            'outcome': outcome,
            **extra,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(record) + '\n')
        except OSError as exc:  # the write happened; a lost audit line must not hide it
            logger.warning('migration audit not written to {}: {}', self._path, exc)


# -- reading the live object a step names ----------------------------------------------------


def _rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and 'data' in value:
        value = cast(dict[str, Any], value)['data']
    if not isinstance(value, list):
        return []
    return [cast(dict[str, Any], v) for v in cast(list[Any], value) if isinstance(v, dict)]


def find_target(networks: list[dict[str, Any]], spec: ResolvedSpec) -> dict[str, Any] | None:
    """The target network by name and VLAN id; None when it does not exist.

    Raises:
        StepFailed: ``TARGET_AMBIGUOUS`` when several match, or one network has the name and
            another the VLAN id (the plan's assumptions no longer hold).
    """
    name = spec.target_name.strip().lower()
    by_name = [n for n in networks if str(n.get('name') or '').strip().lower() == name]
    by_vid = [n for n in networks if n.get('vlan_enabled') and n.get('vlan') == spec.target_vid]
    both = [n for n in by_name if n in by_vid]
    if len(both) > 1 or (not both and (by_name or by_vid)) or len(by_name) > 1:
        raise StepFailed(
            TARGET_AMBIGUOUS,
            f'{len(by_name)} network(s) named {spec.target_name!r} and {len(by_vid)} on VLAN '
            f'{spec.target_vid}: cannot tell which is the target',
        )
    return both[0] if both else None


class _Live:
    """Reads of the live site through the write client, one collection at a time."""

    def __init__(self, client: UniFiClient, spec: ResolvedSpec) -> None:
        self.client, self.spec = client, spec

    async def collection(self, name: str) -> list[dict[str, Any]]:
        endpoint = 'stat/device' if name == 'device' else f'rest/{name}'
        return _rows(await self.client.get(self.client.build_path(endpoint)))

    async def target_id(self) -> str | None:
        found = find_target(await self.collection('networkconf'), self.spec)
        return str(found['_id']) if found else None

    async def read(self, step: Step, target_id: str | None) -> dict[str, Any] | None:
        """The object ``step`` changes, as the controller serves it now (None: absent)."""
        target = step.target
        assert target.collection is not None
        rows = await self.collection(target.collection)
        if target.method == 'POST':
            if target.collection == 'networkconf':
                return find_target(rows, self.spec)
            name = str(step.after.get('name') or '').lower()
            return next((r for r in rows if str(r.get('name') or '').lower() == name), None)
        object_id = target_id if target.object_id == TARGET_ID else target.object_id
        if object_id is None:
            return None
        if target.collection == 'setting':
            return next(
                (
                    r
                    for r in rows
                    if r.get('_id') == object_id and r.get('key') == target.setting_key
                ),
                None,
            )
        return next((r for r in rows if r.get('_id') == object_id), None)


def _matches(step: Step, obj: dict[str, Any] | None, fields: dict[str, Any]) -> bool:
    if step.target.collection == 'device':
        if obj is None:
            return False
        overrides = cast(list[dict[str, Any]], obj.get('port_overrides') or [])
        return overrides_match(overrides, fields)
    return object_matches(obj, fields)


def device_body(device: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """The ``PUT rest/device`` body: the live override array with ``fields`` applied.

    Every other port's entry is copied unchanged (``merge_port_override``); a ``None`` entry
    removes the port's override, a ``None`` field removes that key.
    """
    overrides = copy.deepcopy(cast(list[dict[str, Any]], device.get('port_overrides') or []))
    for idx_text, patch in cast(dict[str, Any], fields.get('port_overrides') or {}).items():
        idx = int(idx_text)
        if patch is None:
            overrides = [e for e in overrides if e.get('port_idx') != idx]
            continue
        sets = {k: v for k, v in patch.items() if v is not None}
        overrides = merge_port_override(overrides, idx, sets)
        for entry in overrides:
            if entry.get('port_idx') == idx:
                for key in [k for k, v in patch.items() if v is None]:
                    entry.pop(key, None)
    body: dict[str, Any] = {
        '_id': device.get('_id'),
        'mac': device.get('mac'),
        'port_overrides': overrides,
    }
    for key in _DEVICE_VERSION_KEYS:
        if key in device:
            body[key] = device[key]
    return body


async def _send(
    client: UniFiClient,
    step: Step,
    live: dict[str, Any] | None,
    after: dict[str, Any],
    target_id: str | None,
    requests: list[list[str]],
) -> None:
    target = step.target
    path = client.build_path(
        target.path.replace(TARGET_ID, target_id) if target_id else target.path
    )
    requests.append([target.method, path])
    if target.method == 'POST':
        await client.post(path, after)
    elif target.method == 'DELETE':
        await client.delete(path)
    elif target.collection == 'device':
        assert live is not None
        await client.put(path, device_body(live, after))
    else:
        assert live is not None
        body = {**live, **after}
        await client.put(path, body)


async def run_step(
    live: _Live, step: Step, requests: list[list[str]], target_id: str | None
) -> tuple[bool, str | None]:
    """Re-read, compare, send, re-read, verify one step.

    Returns:
        ``(written, target_id)``: whether a write was sent (False when the object already
        held ``after``) and the target id afterwards (a created network has one).

    Raises:
        StepFailed: ``PLAN_CORRUPT``, ``TARGET_*``, ``STEP_STALE`` or ``STEP_VERIFY_FAILED``.
    """
    if not step.intact():
        raise StepFailed(PLAN_CORRUPT, f'{step.id}: before no longer matches its fingerprint')
    needs_target = uses_target(step.model_dump(include={'target', 'before', 'after'}))
    if needs_target and target_id is None:
        target_id = await live.target_id()
    # Only deleting the target may find it absent (then there is nothing to delete).
    if needs_target and target_id is None and step.kind != 'delete-network':
        raise StepFailed(
            TARGET_NOT_FOUND,
            f'{step.id}: no network named {live.spec.target_name!r} on VLAN '
            f'{live.spec.target_vid}',
        )
    before = cast(dict[str, Any], resolve_symbols(step.before, target_id))
    after = cast(dict[str, Any], resolve_symbols(step.after, target_id))
    expected = (
        {k: after[k] for k in step.verify_fields if k in after} if step.verify_fields else after
    )
    obj = await live.read(step, target_id)
    if _matches(step, obj, expected):
        return False, target_id
    if not _matches(step, obj, before):
        raise StepFailed(
            STEP_STALE,
            f'{step.id}: the controller no longer holds what the plan expects '
            f'({step.target.describe()}); nothing was sent for this step',
        )
    step.started_at = now()
    await _send(live.client, step, obj, after, target_id, requests)
    step.write_acked_at = now()
    if step.kind == 'create-network':
        target_id = await live.target_id()
    elif step.kind == 'delete-network':
        target_id = None
    obj = await live.read(step, target_id)
    if not _matches(step, obj, expected):
        raise StepFailed(
            STEP_VERIFY_FAILED,
            f'{step.id}: the write was accepted but the re-read does not show it',
        )
    return True, target_id


# -- the gates and the runs ------------------------------------------------------------------


def _load(store: MigrationPlanStore, plan_id: str | None) -> MigrationPlan:
    try:
        return store.resolve(plan_id)
    except (FileNotFoundError, ValueError):
        raise ToolError(
            f'No migration plan {plan_id or "(none yet)"}',
            PLAN_NOT_FOUND,
            suggestion='`unifi-mapper migrate home-vlan plan` writes one.',
        ) from None


def _ran(plan: MigrationPlan, phase: Phase) -> bool:
    """Whether any write of ``phase`` is in place (done, or failed after it was sent)."""
    return any(
        s.status is StepStatus.DONE or (s.status is StepStatus.FAILED and s.write_acked_at)
        for s in plan.phase_steps(phase)
        if not s.manual
    )


def gate_apply(plan: MigrationPlan, phase: Phase) -> None:
    """Refuse (``PLAN_BLOCKED``, ``PHASE_GATE``) unless ``phase`` may be applied now."""
    blocked = [s for s in plan.phase_steps(phase) if s.blocked]
    if blocked:
        raise ToolError(
            f'{len(blocked)} {phase.value} step(s) are blocked: {blocked[0].blocked}',
            PLAN_BLOCKED,
            suggestion='Fix the cause (or plan with --assign-profile), then plan again.',
        )
    index = PHASES.index(phase)
    for earlier in PHASES[:index]:
        state = plan.phase_state(earlier)
        check = plan.checks.get(check_after(earlier).value)
        if state != 'done':
            raise ToolError(
                f'{earlier.value} is {state}; {phase.value} runs only after it is done',
                PHASE_GATE,
                suggestion=f'apply --phase {earlier.value} first.',
            )
        if check is None or check.status == 'FAIL':
            raise ToolError(
                f'{check_after(earlier).value} has '
                + ('not been run' if check is None else 'FAIL rows')
                + f'; {phase.value} waits for it to pass',
                PHASE_GATE,
                suggestion=f'verify --phase {check_after(earlier).value}',
            )
    for later in PHASES[index + 1 :]:
        if _ran(plan, later):
            raise ToolError(
                f'{later.value} has already run; {phase.value} cannot be applied again',
                PHASE_GATE,
            )


def gate_rollback(plan: MigrationPlan, phase: Phase) -> None:
    """Refuse (``PHASE_GATE``) while a later phase still has writes in place."""
    index = PHASES.index(phase)
    for later in PHASES[index + 1 :]:
        if _ran(plan, later):
            raise ToolError(
                f'{later.value} has run; roll it back before {phase.value}',
                PHASE_GATE,
                suggestion=f'rollback --phase {later.value} first.',
            )


async def _ask(
    confirmer: Confirmer, plan: MigrationPlan, phase: Phase, steps: list[Step], action: Action
) -> None:
    decision = await confirmer(plan, phase, steps, action)
    if decision is Decision.UNAVAILABLE:
        raise ToolError(
            'Nothing can ask the human to confirm, so nothing was written',
            CONFIRMATION_UNAVAILABLE,
            suggestion='Run the command in a terminal.',
        )
    if decision is not Decision.ACCEPTED:
        raise ToolError('The human declined; nothing was written', APPLY_DECLINED)


async def _client(client_factory: ClientFactory | None) -> UniFiClient:
    factory = client_factory or default_write_client
    made = factory()
    return await made if isinstance(made, Awaitable) else made


def _gap(first: Step | None, second: Step | None) -> float | None:
    if first is None or second is None or not first.write_acked_at or not second.write_acked_at:
        return None
    start = datetime.fromisoformat(first.write_acked_at)
    end = datetime.fromisoformat(second.write_acked_at)
    return round((end - start).total_seconds(), 3)


async def apply_phase(
    plan_id: str | None,
    phase: Phase,
    confirmer: Confirmer,
    *,
    store: MigrationPlanStore | None = None,
    client_factory: ClientFactory | None = None,
    assume_yes: bool = False,
) -> PhaseResult:
    """Apply one phase of a stored plan after the gates in the module docstring pass.

    Raises:
        ToolError: a gate refused (nothing was sent). A step failure is not raised: the
            result carries it (``ok: False``) with the steps that did run.
    """
    store = store or MigrationPlanStore()
    plan = _load(store, plan_id)
    if assume_yes and phase is Phase.CUTOVER:
        raise ToolError(
            '--yes is refused for the cutover: it is an outage, a human answers',
            YES_REFUSED,
            suggestion='Run apply --phase cutover --apply in a terminal and answer the prompt.',
        )
    return await _run(store, plan, phase, 'apply', confirmer, client_factory, assume_yes)


async def rollback_phase(
    plan_id: str | None,
    phase: Phase,
    confirmer: Confirmer,
    *,
    store: MigrationPlanStore | None = None,
    client_factory: ClientFactory | None = None,
    assume_yes: bool = False,
) -> PhaseResult:
    """Undo the done steps of one phase, newest first. Same gates; its own confirmation."""
    store = store or MigrationPlanStore()
    plan = _load(store, plan_id)
    if assume_yes and phase is Phase.CUTOVER:
        raise ToolError(
            '--yes is refused for rolling back the cutover: it is an outage, a human answers',
            YES_REFUSED,
        )
    return await _run(store, plan, phase, 'rollback', confirmer, client_factory, assume_yes)


def pending_steps(plan: MigrationPlan, phase: Phase, action: Action) -> list[Step]:
    """What a run would do: pending or failed writes in order, or the undo list newest first."""
    steps = plan.phase_steps(phase)
    if action == 'apply':
        return [
            s
            for s in steps
            if s.status in (StepStatus.PENDING, StepStatus.FAILED) and not s.manual
        ]
    undo = [
        s
        for s in steps
        if s.status is StepStatus.DONE or (s.status is StepStatus.FAILED and s.write_acked_at)
    ]
    return list(reversed(undo))


async def _run(
    store: MigrationPlanStore,
    plan: MigrationPlan,
    phase: Phase,
    action: Action,
    confirmer: Confirmer,
    client_factory: ClientFactory | None,
    assume_yes: bool,
) -> PhaseResult:
    try:
        store.claim(plan.id)
    except FileExistsError:
        raise ToolError(
            f'Plan {plan.id} is held by another apply or rollback',
            PLAN_BUSY,
            suggestion=(
                'Wait for it. If none is running, check the controller, then remove '
                f'{store.lock_path(plan.id)}.'
            ),
        ) from None
    result = PhaseResult(plan_id=plan.id, phase=phase, action=action)
    try:
        plan = store.load(plan.id)  # the claim holder reads the newest statuses
        if action == 'apply':
            gate_apply(plan, phase)
        else:
            gate_rollback(plan, phase)
        todo = pending_steps(plan, phase, action)
        result.manual = [s.id for s in plan.phase_steps(phase) if s.manual]
        if not todo:
            result.noop = True
            return result
        shown = todo if action == 'rollback' else plan.phase_steps(phase)
        if not assume_yes:
            await _ask(confirmer, plan, phase, shown, action)
        await _execute(store, plan, phase, action, todo, client_factory, result)
        return result
    finally:
        store.release(plan.id)


async def _execute(
    store: MigrationPlanStore,
    plan: MigrationPlan,
    phase: Phase,
    action: Action,
    todo: list[Step],
    client_factory: ClientFactory | None,
    result: PhaseResult,
) -> None:
    audit = _Audit(store.audit_path(), plan, phase, action)
    client = await _client(client_factory)
    target_id: str | None = None
    acked: dict[str, Step] = {}
    async with client:
        live = _Live(client, plan.spec)
        for step in todo:
            runnable = step if action == 'apply' else step.inverse
            if runnable is None:
                continue
            sent_before = len(result.requests)
            try:
                written, target_id = await run_step(live, runnable, result.requests, target_id)
            except StepFailed as exc:
                _record_failure(step, runnable, action, exc.code, str(exc), result)
                audit.write(
                    runnable, 'failed', error=exc.code, requests=result.requests[sent_before:]
                )
                store.save(plan)
                return
            except ToolError as exc:
                _record_failure(step, runnable, action, exc.error_code, exc.message, result)
                audit.write(
                    runnable, 'error', error=exc.error_code, requests=result.requests[sent_before:]
                )
                store.save(plan)
                return
            except BaseException as exc:
                _record_failure(step, runnable, action, type(exc).__name__, str(exc), result)
                audit.write(runnable, 'error', error=type(exc).__name__)
                store.save(plan)
                raise
            if action == 'apply':
                step.status = StepStatus.DONE
                step.error = None
                step.started_at = runnable.started_at or step.started_at
                step.write_acked_at = runnable.write_acked_at or step.write_acked_at
                step.finished_at = now()
            else:
                step.status = StepStatus.ROLLED_BACK
                step.rolled_back_at = now()
            (result.done if written else result.unchanged).append(step.id)
            acked[runnable.kind] = runnable
            audit.write(
                runnable,
                'written' if written else 'unchanged',
                requests=result.requests[sent_before:],
            )
            store.save(plan)
        if phase is Phase.CUTOVER and action == 'apply':
            gap = _gap(acked.get('park-source'), acked.get('promote-target'))
            if gap is not None:
                plan.inform_gap_s = gap
        elif phase is Phase.CUTOVER:
            gap = _gap(acked.get('undo-promote-target'), acked.get('undo-park-source'))
            if gap is not None:
                plan.rollback_inform_gap_s = gap
        result.inform_gap_s = (
            plan.inform_gap_s if action == 'apply' else plan.rollback_inform_gap_s
        )
        if action == 'rollback':
            for later in PHASES[PHASES.index(phase) :]:
                plan.checks.pop(check_after(later).value, None)
        store.save(plan)


def _record_failure(
    step: Step, runnable: Step, action: Action, code: str, message: str, result: PhaseResult
) -> None:
    result.ok = False
    result.failed_step = step.id
    result.error_code = code
    result.error = message
    step.error = f'{code}: {message}'
    if action == 'apply':
        step.status = StepStatus.FAILED
        step.started_at = runnable.started_at
        step.write_acked_at = runnable.write_acked_at
