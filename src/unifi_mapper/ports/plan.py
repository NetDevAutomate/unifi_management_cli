"""The port-change plan: the one artefact authority attaches to.

A :class:`PortChangePlan` is produced by a read (``plan_port_change``), stored on disk by
:class:`PortPlanStore`, reviewed by a human, and consumed exactly once by
``apply_port_plan`` (MCP, with elicitation) or ``unifi-mapper ports apply`` (CLI). It
carries the whole ``port_overrides`` array before and after, so a reviewer sees that only
one port changes, and a fingerprint of the before-array so apply can refuse a plan the
device has moved on from (``PLAN_STALE``). A plan is immutable once written; its
``status`` is the only field the store updates.

Apply **claims** a plan before it asks the human (:meth:`PortPlanStore.claim`): an atomic
``<id>.applying`` lock file (``O_CREAT | O_EXCL``) plus ``status: applying``. Two applies of
one plan, from two agent sessions or an agent and the CLI, therefore ask once and write once;
the loser sees ``PLAN_ALREADY_USED``. A claim the gates then refuse (declined, no elicitation,
held) is released, so the plan stays usable from the CLI as the refusal promises.

Plans live under ``~/.local/state/unifi_management_cli/port-plans/`` (or ``UNIFI_PORT_PLAN_DIR``)
so that a plan made over MCP can be applied from the CLI on another path (Wi-Fi) if the port
change cuts the agent's own connection. The MCP server and the CLI must read the same
directory, so the override is a plain setting: in the environment, or in the config file both
load.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from pydantic import BaseModel, Field, model_validator
from typing import Any, Literal
from unifi_mapper.ports.overrides import overrides_diff


#: ``portconf_id`` a plan writes for a profile that does not exist until apply creates it.
NEW_PROFILE_PLACEHOLDER = '__new_profile__'

DEFAULT_PLAN_DIR = Path('~/.local/state/unifi_management_cli/port-plans').expanduser()
#: Overrides the plan directory (a path; ``~`` expanded). Read when a store is built, not at
#: import, so a server that loaded it from its config file sees it.
PLAN_DIR_ENV = 'UNIFI_PORT_PLAN_DIR'
_PLAN_ID_RE = re.compile(r'^port-[0-9A-Za-z]+(-[0-9a-f]{4})?$')


class PlanStatus(StrEnum):
    """A plan's lifecycle; the only field the store rewrites after creation."""

    PLANNED = 'planned'
    APPLYING = 'applying'
    APPLIED = 'applied'
    FAILED = 'failed'
    SUPERSEDED = 'superseded'


class ProfileSpec(BaseModel):
    """Which profile the port ends up on: an existing one by id, or one to create."""

    existing_id: str | None = None
    create: dict[str, Any] | None = Field(
        default=None, description='rest/portconf payload for a profile that does not exist yet'
    )

    @model_validator(mode='after')
    def _one_of(self) -> ProfileSpec:
        if (self.existing_id is None) == (self.create is None):
            raise ValueError('ProfileSpec needs exactly one of existing_id or create')
        return self

    @property
    def creates(self) -> bool:
        """True when apply must ``POST rest/portconf`` before assigning the profile."""
        return self.create is not None


class NetworkRef(BaseModel):
    """A network as the human knows it: its name and VLAN id."""

    name: str
    vlan: int

    def describe(self) -> str:
        """``'Home LAN (1)'``."""
        return f'{self.name} ({self.vlan})'


class TrunkContent(BaseModel):
    """What the target profile carries, for the human: native, tagged networks, link mode.

    Resolved at plan time (the planner has the networks and profiles in hand) so the
    confirmation needs no extra read. ``tagged`` is ``'all'`` for a forward-all profile.
    """

    native: NetworkRef | None = None
    tagged: list[NetworkRef] | Literal['all'] = Field(default_factory=list)
    link: str = Field(default='autoneg', description="'autoneg' or 'keeps <speed> pinned'")

    def describe(self) -> str:
        """``'native Home LAN (1); tagged CCTV (10), Management (255); keeps 2.5 Gbps pinned'``."""
        native = f'native {self.native.describe()}' if self.native else 'native unknown'
        if self.tagged == 'all':
            tagged = 'tagged all networks'
        elif self.tagged:
            tagged = 'tagged ' + ', '.join(
                n.describe() for n in sorted(self.tagged, key=lambda n: n.vlan)
            )
        else:
            tagged = 'no tagged networks'
        return f'{native}; {tagged}; {self.link}'


def describe_override(entry: Mapping[str, Any], profile_names: Mapping[str, str]) -> str:
    """One side of a diff entry as a human reads it.

    ``portconf_id`` becomes ``profile 'Name'`` (``<new: name>`` for the placeholder, ``profile
    <id>`` for an id the plan did not resolve); every other key is ``key=value``; an empty side
    is the port-table default.
    """
    if not entry:
        return '(no override: the port table default)'
    parts: list[str] = []
    for key in sorted(entry):
        value = entry[key]
        if key != 'portconf_id':
            parts.append(f'{key}={json.dumps(value)}')
        elif value == NEW_PROFILE_PLACEHOLDER:
            parts.append(f'<new: {profile_names.get(value, "profile")}>')
        elif value in profile_names:
            parts.append(f'profile {profile_names[value]!r}')
        else:
            parts.append(f'profile {value}')
    return ', '.join(parts)


def describe_diff(
    diff: list[dict[str, Any]], profile_names: Mapping[str, str]
) -> list[dict[str, Any]]:
    """``diff`` (from :func:`overrides_diff`) with each side rendered by :func:`describe_override`."""
    return [
        {
            'port_idx': entry.get('port_idx'),
            'before': describe_override(entry.get('before') or {}, profile_names),
            'after': describe_override(entry.get('after') or {}, profile_names),
        }
        for entry in diff
    ]


def _new_id() -> str:
    return f'port-{datetime.now(UTC).strftime("%Y%m%dT%H%M%S")}-{secrets.token_hex(2)}'


class PortChangePlan(BaseModel):
    """One reviewable, apply-once change to one switch port's profile override."""

    id: str = Field(default_factory=_new_id)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: PlanStatus = PlanStatus.PLANNED
    switch_mac: str
    switch_id: str
    switch_name: str
    port_idx: int
    before_overrides: list[dict[str, Any]]
    after_overrides: list[dict[str, Any]]
    baseline_fingerprint: str = Field(description='fingerprint(before_overrides) at plan time')
    profile: ProfileSpec
    profile_name: str = ''
    profile_names: dict[str, str] = Field(
        default_factory=dict,
        description='portconf_id -> profile name for every id in the diff, resolved at plan time',
    )
    carries: TrunkContent | None = Field(
        default=None, description='what the target profile carries, for the confirmation'
    )
    held: bool = False
    allow_held: bool = False
    rollback_of: str | None = None
    notes: list[str] = Field(default_factory=list)

    def diff(self) -> list[dict[str, Any]]:
        """Per-port ``{port_idx, before, after}`` for every override entry that changes."""
        return overrides_diff(self.before_overrides, self.after_overrides)

    def describe_diff(self) -> list[dict[str, Any]]:
        """:meth:`diff` with both sides rendered for a human (profile names, not ids)."""
        return describe_diff(self.diff(), self.profile_names)

    def cli_apply_command(self) -> str:
        """The terminal command that applies this plan (the fallback and recovery path)."""
        return f'unifi-mapper ports apply --plan {self.id}'

    def rollback_plan(self) -> PortChangePlan:
        """A plan that puts the port back: before and after swapped, same held flags.

        A profile the forward plan created is left in place; deleting a profile that other
        ports may have adopted since is a different, riskier change.
        """
        before_entry = next(
            (e for e in self.before_overrides if e.get('port_idx') == self.port_idx), {}
        )
        from unifi_mapper.ports.overrides import fingerprint  # local: keeps module import light

        previous_id = before_entry.get('portconf_id')
        return PortChangePlan(
            switch_mac=self.switch_mac,
            switch_id=self.switch_id,
            switch_name=self.switch_name,
            port_idx=self.port_idx,
            before_overrides=self.after_overrides,
            after_overrides=self.before_overrides,
            baseline_fingerprint=fingerprint(self.after_overrides),
            profile=ProfileSpec(existing_id=previous_id or 'inherit'),
            profile_name=self.profile_names.get(str(previous_id), '(previous)'),
            profile_names=dict(self.profile_names),
            held=self.held,
            allow_held=self.allow_held,
            rollback_of=self.id,
            notes=[f'rollback of {self.id}'],
        )


def default_plan_dir() -> Path:
    """The plan directory: ``UNIFI_PORT_PLAN_DIR`` when set and non-empty, else the default."""
    raw = os.environ.get(PLAN_DIR_ENV, '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_PLAN_DIR


class PortPlanStore:
    """Plans as one JSON file each under a directory; ids are validated before use."""

    def __init__(self, directory: Path | None = None) -> None:
        """Use ``directory`` for plan files (created on first save); None reads the setting."""
        self._dir = directory if directory is not None else default_plan_dir()

    @property
    def directory(self) -> Path:
        """Where this store keeps its plan files."""
        return self._dir

    def _path(self, plan_id: str) -> Path:
        # Reject anything that is not our own id shape, so a plan id from a tool call can
        # never name a path outside the plan directory.
        if not _PLAN_ID_RE.match(plan_id):
            raise ValueError(f'not a plan id: {plan_id!r}')
        return self._dir / f'{plan_id}.json'

    def save(self, plan: PortChangePlan) -> Path:
        """Write ``plan`` (overwriting any file with its id) and return the path."""
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(plan.id)
        path.write_text(plan.model_dump_json(indent=2))
        return path

    def load(self, plan_id: str) -> PortChangePlan:
        """Read the plan with ``plan_id``.

        Raises:
            ValueError: ``plan_id`` is not in the plan id shape.
            FileNotFoundError: no such plan.
        """
        path = self._path(plan_id)
        if not path.is_file():
            raise FileNotFoundError(path)
        return PortChangePlan.model_validate_json(path.read_text())

    def mark(self, plan: PortChangePlan, status: PlanStatus) -> PortChangePlan:
        """Save and return a copy of ``plan`` with ``status``.

        A terminal status (anything but ``PLANNED`` and ``APPLYING``) also removes the
        ``.applying`` lock, so a finished plan leaves nothing behind.
        """
        updated = plan.model_copy(update={'status': status})
        try:
            self.save(updated)
        finally:
            if status not in (PlanStatus.PLANNED, PlanStatus.APPLYING):
                self._unlock(plan.id)
        return updated

    def lock_path(self, plan_id: str) -> Path:
        """The lock file a claim creates for ``plan_id``."""
        return self._path(plan_id).with_suffix('.applying')

    def claim(self, plan: PortChangePlan) -> PortChangePlan:
        """Take ``plan`` for one apply: create its lock atomically and mark it ``APPLYING``.

        Raises:
            FileExistsError: another apply holds the plan (or died holding it; the lock path
                is in the error so the operator can judge and remove it).
        """
        self._dir.mkdir(parents=True, exist_ok=True)
        lock = self.lock_path(plan.id)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, f'{os.getpid()}\n'.encode())
        finally:
            os.close(fd)
        return self.mark(plan, PlanStatus.APPLYING)

    def release(self, plan: PortChangePlan) -> PortChangePlan:
        """Give a claimed plan back: ``PLANNED`` again, lock removed. Idempotent."""
        updated = self.mark(plan, PlanStatus.PLANNED)
        self._unlock(plan.id)
        return updated

    def _unlock(self, plan_id: str) -> None:
        try:
            self.lock_path(plan_id).unlink()
        except FileNotFoundError:
            pass

    def list(self) -> list[PortChangePlan]:
        """Every stored plan, oldest first (ids sort by creation time)."""
        if not self._dir.is_dir():
            return []
        plans = [
            PortChangePlan.model_validate_json(p.read_text())
            for p in self._dir.glob('port-*.json')
        ]
        return sorted(plans, key=lambda p: p.id)
