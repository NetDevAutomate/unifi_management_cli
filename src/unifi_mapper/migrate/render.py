"""Terminal tables for the migration commands (Rich), kept out of ``typer_cli.py``.

Owns how a snapshot summary, a check report, a plan, a phase preview, an apply or rollback
result and a snapshot diff look on screen. Pure presentation: every function takes the model
and a Rich console and prints; nothing here reads or writes the controller or the disk.
"""

from __future__ import annotations

import json
from pathlib import Path
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typing import Any
from unifi_mapper.migrate.apply import PhaseResult
from unifi_mapper.migrate.plan import MigrationPlan, Phase, Step, StepStatus
from unifi_mapper.migrate.snapshot import Snapshot
from unifi_mapper.migrate.validate import Report


STATUS_STYLE = {'PASS': 'green', 'WARN': 'yellow', 'FAIL': 'red'}
STEP_STYLE = {
    StepStatus.PENDING: 'white',
    StepStatus.DONE: 'green',
    StepStatus.FAILED: 'red',
    StepStatus.SKIPPED: 'dim',
    StepStatus.MANUAL: 'cyan',
    StepStatus.ROLLED_BACK: 'magenta',
}
MAX_VALUE = 70


def _short(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return text if len(text) <= MAX_VALUE else text[: MAX_VALUE - 3] + '...'


def snapshot_summary(console: Console, snapshot: Snapshot, path: Path | None) -> None:
    """Counts per collection, the gaps and the stripped-secret count."""
    table = Table(title=f'Snapshot {snapshot.label} ({snapshot.captured_at})')
    table.add_column('Collection')
    table.add_column('Objects', justify='right')
    for name in ('networkconf', 'portconf', 'wlanconf', 'setting', 'user', 'device', 'sta'):
        table.add_row(name, str(len(getattr(snapshot, name))))
    for name in ('firewall_policies', 'firewall_zones'):
        value = getattr(snapshot, name)
        table.add_row(name, '-' if value is None else str(len(value)))
    console.print(table)
    console.print(f'Controller version: {escape(str(snapshot.controller_version or "unknown"))}')
    if snapshot.user_total is not None:
        console.print(f'Fixed-IP users kept: {len(snapshot.user)} of {snapshot.user_total}')
    for gap in snapshot.gaps:
        console.print(f'[yellow]not read[/yellow] {escape(gap.endpoint)}: {escape(gap.error)}')
    console.print(f'Secret keys stripped: {len(snapshot.stripped)}')
    if path is not None:
        console.print(f'Saved: {escape(str(path))}')


def report(console: Console, result: Report) -> None:
    """The check table, then the un-profiled ports when the report lists them."""
    table = Table(title=f'{result.phase.value}: {result.status}')
    table.add_column('Check')
    table.add_column('Status')
    table.add_column('Evidence', overflow='fold')
    for check in result.checks:
        style = STATUS_STYLE[check.status]
        table.add_row(
            escape(check.name), f'[{style}]{check.status}[/{style}]', escape(check.evidence)
        )
    console.print(table)
    if result.inventory is not None and result.inventory.unprofiled_ports:
        ports = Table(title='Ports with no profile of their own')
        for column in ('Switch', 'Port', 'Name', 'Clients', 'Tags'):
            ports.add_column(column)
        for item in result.inventory.unprofiled_ports:
            ports.add_row(
                escape(str(item.detail.get('switch'))),
                str(item.detail.get('port_idx')),
                escape(str(item.detail.get('port_name') or '')),
                escape(', '.join(item.detail.get('clients') or []) or '-'),
                escape(', '.join(item.tags)),
            )
        console.print(ports)
    warns = [c for c in result.checks if c.status == 'WARN']
    if warns:
        console.print(
            f'[yellow]{len(warns)} WARN row(s): read them before the next phase.[/yellow]'
        )


def steps_table(title: str, steps: list[Step], *, detail: bool = False) -> Table:
    """One row per step: id, status, the write, the title (and before/after with ``detail``)."""
    table = Table(title=title, show_lines=detail)
    for column in ('Step', 'Status', 'Write', 'What'):
        table.add_column(column, overflow='fold')
    if detail:
        table.add_column('Before', overflow='fold')
        table.add_column('After', overflow='fold')
    for step in steps:
        style = 'red' if step.blocked else STEP_STYLE[step.status]
        status = 'BLOCKED' if step.blocked else step.status.value
        what = step.title + (f' -- {step.blocked}' if step.blocked else '')
        for note in step.notes:
            what += f'\n  note: {note}'
        for line in step.instructions:
            what += f'\n  do: {line}'
        row = [
            escape(step.id),
            f'[{style}]{status}[/{style}]',
            escape(step.target.describe()),
            escape(what),
        ]
        if detail:
            row += [escape(_short(step.before)), escape(_short(step.after))]
        table.add_row(*row)
    return table


def plan(
    console: Console, migration: MigrationPlan, *, phase: Phase | None = None, detail: bool = False
) -> None:
    """The plan's header, then each phase's steps."""
    spec = migration.spec
    console.print(
        f'Plan [bold]{escape(migration.id)}[/bold] from snapshot '
        f'{escape(migration.snapshot_label)}: '
        f'{escape(spec.source_name)} -> {escape(spec.target_name)} (VLAN {spec.target_vid}); '
        f'temp {escape(spec.temp_subnet)}, parking {escape(spec.parking_subnet)}, final '
        f'{escape(spec.final_subnet)}'
    )
    summary = migration.summary()
    for name, row in summary.items():
        if phase is not None and name != phase.value:
            continue
        console.print(
            steps_table(
                f'{name}: {row["writes"]} write(s), {row["manual"]} manual, state {row["state"]}',
                migration.phase_steps(Phase(name)),
                detail=detail,
            )
        )
    for check, kept in migration.checks.items():
        style = STATUS_STYLE[kept.status]
        console.print(f'{escape(check)}: [{style}]{kept.status}[/{style}] at {escape(kept.at)}')
    if migration.inform_gap_s is not None:
        console.print(f'Inform gap at cutover: {migration.inform_gap_s:.1f} s')
    for note in migration.notes:
        console.print(f'[yellow]note[/yellow] {escape(note)}')


def preview(
    console: Console, migration: MigrationPlan, phase: Phase, steps: list[Step], action: str
) -> None:
    """What one apply or rollback will send, with before and after per step."""
    verb = 'roll back' if action == 'rollback' else 'apply'
    console.print(
        steps_table(f'About to {verb} {phase.value} of {migration.id}', steps, detail=True)
    )
    if phase is Phase.CUTOVER:
        console.print(
            '[bold red]This is the outage[/bold red]: clients on '
            f'{escape(migration.spec.source_name)} lose the network until the profiles, '
            'overrides and SSIDs are repointed. Run it from a seat on another network.'
        )


def result(console: Console, outcome: PhaseResult) -> None:
    """What an apply or rollback did, and the failed step if it stopped."""
    verb = 'rolled back' if outcome.action == 'rollback' else 'applied'
    if outcome.noop:
        console.print(
            f'[yellow]Nothing to do[/yellow] in {outcome.phase.value}: no pending write.'
        )
    elif outcome.ok:
        console.print(
            f'[green]{outcome.phase.value} {verb}[/green]: {len(outcome.done)} step(s) written, '
            f'{len(outcome.unchanged)} already in place'
        )
    else:
        console.print(
            f'[red]{outcome.phase.value} stopped at {escape(str(outcome.failed_step))}[/red] '
            f'({escape(str(outcome.error_code))}): {escape(str(outcome.error))}'
        )
        console.print(
            f'{len(outcome.done)} step(s) were written before it; a re-run resumes there.'
        )
    if outcome.inform_gap_s is not None:
        console.print(f'Inform gap: {outcome.inform_gap_s:.1f} s')
    for step_id in outcome.manual:
        console.print(f'[cyan]manual[/cyan] {escape(step_id)}: see `show` for the instructions')


def diff(console: Console, rows: list[dict[str, Any]]) -> None:
    """The snapshot diff as one row per changed field."""
    if not rows:
        console.print('No difference.')
        return
    table = Table(title='Snapshot diff')
    for column in ('Collection', 'Object', 'Change', 'Field', 'Before', 'After'):
        table.add_column(column, overflow='fold')
    for row in rows:
        fields = row['fields'] or {'': [None, None]}
        for key, (before, after) in fields.items():
            table.add_row(
                row['collection'],
                escape(str(row['name'])),
                row['change'],
                escape(key),
                escape(_short(before)) if key else '',
                escape(_short(after)) if key else '',
            )
    console.print(table)
