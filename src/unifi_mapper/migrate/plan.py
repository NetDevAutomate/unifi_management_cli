"""The migration plan and its steps: the artefact the human reviews and apply consumes.

Owns :class:`MigrationPlan`, :class:`Step` and the field-matching rules apply and rollback
share. A step names one controller write (``target``: method and path under the site API),
the fields it changes exactly as the planner expects to find them (``before``) and the fields
it sets (``after``), its ``inverse`` (the step that puts ``before`` back) and a
``precondition_fingerprint`` over ``before``, so a hand-edited plan is refused.

``before`` and ``after`` hold top-level fields of the object; ``None`` means "absent or
null". Device steps hold ``{'port_overrides': {'<port_idx>': fields | None}}``, where a
``None`` entry means "no override entry for that port". Values may name the target network
symbolically (``$target_id``): its ``_id`` does not exist until the prestage phase creates
it, and apply resolves it from the controller by name and VLAN id.

A ``manual`` step is a checklist item for what the API cannot do (zone membership, an
inform-host override, a third-party switch); apply shows it and never sends anything for it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime
from enum import StrEnum
from pydantic import BaseModel, Field
from typing import Any, Literal, cast
from unifi_mapper.migrate.spec import ResolvedSpec


TARGET_ID = '$target_id'


class Phase(StrEnum):
    """The three phases that write, in the order they run."""

    PRESTAGE = 'prestage'
    CUTOVER = 'cutover'
    CLEANUP = 'cleanup'


PHASES: tuple[Phase, ...] = (Phase.PRESTAGE, Phase.CUTOVER, Phase.CLEANUP)


class CheckSet(StrEnum):
    """The read-only check sets; ``post-<phase>`` runs after that phase."""

    PREFLIGHT = 'preflight'
    POST_PRESTAGE = 'post-prestage'
    POST_CUTOVER = 'post-cutover'
    POST_CLEANUP = 'post-cleanup'


def check_after(phase: Phase) -> CheckSet:
    """The check set that must pass after ``phase`` before the next phase may run."""
    return CheckSet(f'post-{phase.value}')


class StepStatus(StrEnum):
    """A step's lifecycle. ``manual`` steps are checklist items; nothing is sent for them."""

    PENDING = 'pending'
    DONE = 'done'
    FAILED = 'failed'
    SKIPPED = 'skipped'
    MANUAL = 'manual'
    ROLLED_BACK = 'rolled_back'


Collection = Literal['networkconf', 'portconf', 'wlanconf', 'setting', 'user', 'device']


class Target(BaseModel):
    """The write a step sends: a method and a path under ``/api/s/<site>/``."""

    method: Literal['POST', 'PUT', 'DELETE', 'NONE']
    path: str = ''
    collection: Collection | None = None
    object_id: str | None = None
    setting_key: str | None = None

    def describe(self) -> str:
        """``'PUT rest/portconf/<id>'``, or ``'manual'``."""
        return 'manual' if self.method == 'NONE' else f'{self.method} {self.path}'


def fingerprint(fields: dict[str, Any]) -> str:
    """SHA-256 of ``fields`` with keys sorted: the precondition a step was planned against."""
    canonical = json.dumps(fields, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


class Step(BaseModel):
    """One controller write (or one manual checklist item) and how to undo it."""

    id: str
    phase: Phase
    kind: str
    key: str = Field(description='the inventory key of the object it changes')
    title: str
    target: Target
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    inverse: Step | None = None
    precondition_fingerprint: str = ''
    status: StepStatus = StepStatus.PENDING
    blocked: str | None = Field(default=None, description='why the planner would not plan it')
    optional: bool = False
    verify_fields: list[str] | None = Field(
        default=None,
        description='the after-fields the re-read must show; None: all of them (a created '
        'object is checked on its identity, the controller may normalise the rest)',
    )
    instructions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    started_at: str | None = None
    write_acked_at: str | None = None
    finished_at: str | None = None
    rolled_back_at: str | None = None
    error: str | None = None

    @property
    def manual(self) -> bool:
        """A checklist item: shown, never sent."""
        return self.target.method == 'NONE'

    def seal(self) -> Step:
        """Set the fingerprint over ``before`` (and the inverse's); returns self."""
        self.precondition_fingerprint = fingerprint(self.before)
        if self.inverse is not None:
            self.inverse.seal()
        return self

    def intact(self) -> bool:
        """The fingerprint still matches ``before``: the plan file was not edited."""
        return self.precondition_fingerprint == fingerprint(self.before)


Step.model_rebuild()


class CheckRecord(BaseModel):
    """The outcome of one ``verify`` run, kept on the plan for the phase gates."""

    at: str
    status: Literal['PASS', 'WARN', 'FAIL']
    fails: list[str] = Field(default_factory=list)
    warns: list[str] = Field(default_factory=list)


def _plan_id() -> str:
    return f'mig-{datetime.now(UTC).strftime("%Y%m%dT%H%M%S")}-{secrets.token_hex(2)}'


def now() -> str:
    """The wall clock, ISO 8601 with milliseconds (step timestamps)."""
    return datetime.now(UTC).isoformat(timespec='milliseconds')


class MigrationPlan(BaseModel):
    """Every step of the migration, by phase, with what was done and checked so far."""

    id: str = Field(default_factory=_plan_id)
    migration_id: str
    created_at: str = Field(default_factory=now)
    snapshot_label: str
    spec: ResolvedSpec
    include_deletes: bool = False
    include_renames: bool = False
    steps: list[Step] = Field(default_factory=list)
    checks: dict[str, CheckRecord] = Field(default_factory=dict)
    source_clients_at_plan: int = 0
    inform_gap_s: float | None = None
    rollback_inform_gap_s: float | None = None
    notes: list[str] = Field(default_factory=list)

    def phase_steps(self, phase: Phase) -> list[Step]:
        """The steps of ``phase``, in order."""
        return [s for s in self.steps if s.phase is phase]

    def step(self, step_id: str) -> Step:
        """The step with ``step_id``.

        Raises:
            KeyError: no such step.
        """
        for s in self.steps:
            if s.id == step_id:
                return s
        raise KeyError(step_id)

    def blocked(self) -> list[Step]:
        """Steps the planner would not plan (every phase)."""
        return [s for s in self.steps if s.blocked]

    def phase_state(self, phase: Phase) -> str:
        """``pending``, ``partial``, ``done``, ``failed`` or ``rolled_back`` for ``phase``.

        Manual and skipped steps count as done; a phase with no writes is ``done``.
        """
        writes = [s for s in self.phase_steps(phase) if not s.manual]
        statuses = {s.status for s in writes}
        if not writes or statuses <= {StepStatus.DONE, StepStatus.SKIPPED}:
            return 'done'
        if StepStatus.FAILED in statuses:
            return 'failed'
        if statuses <= {StepStatus.ROLLED_BACK, StepStatus.SKIPPED, StepStatus.PENDING} and (
            StepStatus.ROLLED_BACK in statuses
        ):
            return 'rolled_back'
        if statuses <= {StepStatus.PENDING}:
            return 'pending'
        return 'partial'

    def summary(self) -> dict[str, Any]:
        """Per phase: the step count, writes, manual items, blocked steps and state."""
        out: dict[str, Any] = {}
        for phase in PHASES:
            steps = self.phase_steps(phase)
            out[phase.value] = {
                'steps': len(steps),
                'writes': sum(1 for s in steps if not s.manual),
                'manual': sum(1 for s in steps if s.manual),
                'blocked': [s.id for s in steps if s.blocked],
                'state': self.phase_state(phase),
            }
        return out


def resolve_symbols(value: Any, target_id: str | None) -> Any:
    """``value`` with every ``$target_id`` string replaced (deeply); unchanged if None."""
    if target_id is None:
        return value
    if isinstance(value, dict):
        return {
            (target_id if k == TARGET_ID else k): resolve_symbols(v, target_id)
            for k, v in cast(dict[Any, Any], value).items()
        }
    if isinstance(value, list):
        return [resolve_symbols(v, target_id) for v in cast(list[Any], value)]
    if value == TARGET_ID:
        return target_id
    return value


def uses_target(value: Any) -> bool:
    """Whether ``$target_id`` occurs anywhere in ``value``."""
    return TARGET_ID in json.dumps(value, default=str)


def object_matches(obj: dict[str, Any] | None, fields: dict[str, Any]) -> bool:
    """Every field equals ``obj``'s; ``None`` matches an absent or null field.

    An empty ``fields`` matches only an absent object (``None``): a step that creates an
    object expects none, and the inverse of a delete expects none either.
    """
    if not fields:
        return obj is None
    if obj is None:
        return False
    return all(obj.get(key) == value for key, value in fields.items())


def overrides_match(overrides: list[dict[str, Any]], fields: dict[str, Any]) -> bool:
    """Device form of :func:`object_matches` over ``{'port_overrides': {idx: fields|None}}``."""
    by_idx = {str(e.get('port_idx')): e for e in overrides}
    for idx, expected in cast(dict[str, Any], fields.get('port_overrides') or {}).items():
        entry = by_idx.get(str(idx))
        if expected is None:
            if entry is not None:
                return False
            continue
        if entry is None or not all(entry.get(k) == v for k, v in expected.items()):
            return False
    return True
