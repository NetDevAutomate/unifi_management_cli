"""Migration plans on disk, and the claim one apply or rollback holds while it runs.

Owns :class:`MigrationPlanStore`. Plans live beside the migration's snapshots
(``<migrations dir>/<migration id>/plan-<plan id>.json``) and are rewritten after every step,
atomically (a temporary file and ``os.replace``), so a crash mid-phase leaves the statuses of
the steps that ran. A claim is the port-plan store's: an ``O_CREAT | O_EXCL`` lock file next
to the plan, so two applies of one plan (two terminals) cannot both write; the loser sees
``PLAN_BUSY``. The lock names the holder's pid; a lock left by a dead process is removed by
hand after checking the controller, which the refusal says.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unifi_mapper.migrate.plan import MigrationPlan
from unifi_mapper.migrate.snapshot import DEFAULT_MIGRATION_ID, check_name, default_migration_dir


_PLAN_ID_RE = re.compile(r'^mig-[0-9]{8}T[0-9]{6}-[0-9a-f]{4}$')


class MigrationPlanStore:
    """The plans of one migration, one JSON file each."""

    def __init__(self, migration_id: str = DEFAULT_MIGRATION_ID, base: Path | None = None):
        """Use ``base/<migration_id>``; ``base`` None reads ``UNIFI_MIGRATION_DIR``."""
        self.migration_id = check_name(migration_id, 'migration id')
        self.directory = (base if base is not None else default_migration_dir()) / migration_id

    def path(self, plan_id: str) -> Path:
        """The file for ``plan_id``.

        Raises:
            ValueError: not a plan id (so an argument can never name another path).
        """
        if not _PLAN_ID_RE.match(plan_id):
            raise ValueError(f'not a migration plan id: {plan_id!r}')
        return self.directory / f'plan-{plan_id}.json'

    def save(self, plan: MigrationPlan) -> Path:
        """Write ``plan`` atomically and return its path."""
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path(plan.id)
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(plan.model_dump_json(indent=2), encoding='utf-8')
        os.replace(tmp, path)
        return path

    def load(self, plan_id: str) -> MigrationPlan:
        """Read one plan.

        Raises:
            ValueError: not a plan id.
            FileNotFoundError: no such plan.
        """
        path = self.path(plan_id)
        if not path.is_file():
            raise FileNotFoundError(path)
        return MigrationPlan.model_validate(json.loads(path.read_text(encoding='utf-8')))

    def ids(self) -> list[str]:
        """Every plan id, oldest first (ids sort by creation time)."""
        if not self.directory.is_dir():
            return []
        found = [p.stem.removeprefix('plan-') for p in self.directory.glob('plan-mig-*.json')]
        return sorted(i for i in found if _PLAN_ID_RE.match(i))

    def latest(self) -> MigrationPlan:
        """The newest plan.

        Raises:
            FileNotFoundError: there is none.
        """
        ids = self.ids()
        if not ids:
            raise FileNotFoundError(self.directory / 'plan-*.json')
        return self.load(ids[-1])

    def resolve(self, plan_id: str | None) -> MigrationPlan:
        """``plan_id``, or the newest plan when None."""
        return self.latest() if plan_id is None else self.load(plan_id)

    def lock_path(self, plan_id: str) -> Path:
        """The lock file a claim creates."""
        return self.path(plan_id).with_suffix('.applying')

    def claim(self, plan_id: str) -> None:
        """Take the plan for one apply or rollback.

        Raises:
            FileExistsError: another run holds it (or died holding it).
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path(plan_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, f'{os.getpid()}\n'.encode())
        finally:
            os.close(fd)

    def release(self, plan_id: str) -> None:
        """Drop the claim. Idempotent."""
        try:
            self.lock_path(plan_id).unlink()
        except FileNotFoundError:
            pass

    def audit_path(self) -> Path:
        """The JSON-lines write audit of this migration."""
        return self.directory / 'writes.jsonl'
