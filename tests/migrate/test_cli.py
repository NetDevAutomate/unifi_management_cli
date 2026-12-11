"""``unifi-mapper migrate home-vlan``: the commands, offline and against the localhost stub.

The stub runs reach only 127.0.0.1: the read side is the CLI's own guarded shared client
pointed at the stub, the write side ``default_write_client`` with the stub's credentials.
Credentials are isolated (no real config, Keychain or 1Password), and the migration
directory is the test's own.
"""

from __future__ import annotations

import json
import pytest
from collections.abc import Iterator
from pathlib import Path
from tests.contract.controller_stub import ControllerStub
from tests.migrate.conftest import PARKING, TEMP, site
from typer.testing import CliRunner
from typing import Any
from unifi_mapper import typer_cli
from unifi_mapper.core.utils.client import SharedControllerClient
from unifi_mapper.migrate import apply as apply_module
from unifi_mapper.migrate.snapshot import SnapshotStore
from unifi_mapper.migrate.store import MigrationPlanStore
from unifi_mapper.typer_cli import app


runner = CliRunner()
SUBNETS = ['--temp-subnet', TEMP, '--parking-subnet', PARKING]
HV = ['migrate', 'home-vlan']


@pytest.fixture
def migrations(
    isolated_credentials: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """The test's migration directory, set after the credential isolation replaced environ."""
    path = tmp_path / 'migrations'
    monkeypatch.setenv('UNIFI_MIGRATION_DIR', str(path))
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)
    return path


@pytest.fixture
def stub(
    migrations: Path, allow_loopback: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ControllerStub]:
    with ControllerStub() as running:
        creds = running.credentials()

        async def stub_credentials() -> Any:
            return creds

        monkeypatch.setattr(
            typer_cli, '_shared_client_factory', lambda: SharedControllerClient(creds)
        )
        monkeypatch.setattr(apply_module, 'get_credentials', stub_credentials)
        yield running


def tty(monkeypatch: pytest.MonkeyPatch, value: bool = True) -> None:
    monkeypatch.setattr(typer_cli, '_stdin_is_a_tty', lambda: value)


def saved_site(label: str = 'pre') -> None:
    SnapshotStore().save(site(label=label))


def invoke(*args: str, input: str | None = None) -> Any:  # noqa: A002 - CliRunner's name
    return runner.invoke(app, [*HV, *args], input=input)


def test_plan_show_and_dry_runs_offline(migrations: Path) -> None:
    saved_site()
    planned = invoke('plan', *SUBNETS, '--json')
    assert planned.exit_code == 0, planned.output
    data = json.loads(planned.stdout)
    assert data['summary']['prestage']['writes'] == 7
    assert Path(data['path']).is_file()

    shown = invoke('show', '--phase', 'cutover')
    assert shown.exit_code == 0, shown.output
    assert 'park-source' in shown.stdout and 'prestage-' not in shown.stdout
    assert json.loads(invoke('show', '--json').stdout)['id'] == data['id']

    dry = invoke('apply', '--phase', 'prestage')
    assert dry.exit_code == 0 and 'Dry run' in dry.stdout
    gated = invoke('apply', '--phase', 'cutover', '--json')
    assert json.loads(gated.stdout)['would_refuse'].startswith('PHASE_GATE')
    gated_text = invoke('apply', '--phase', 'cutover')
    assert 'would refuse now' in gated_text.stderr
    back = invoke('rollback', '--phase', 'prestage')
    assert back.exit_code == 0 and 'nothing written' in back.stdout


def test_offline_refusals(migrations: Path) -> None:
    no_snapshot = invoke('plan')
    assert no_snapshot.exit_code == 1 and 'no snapshot yet' in no_snapshot.stderr
    assert invoke('show').exit_code == 1
    assert invoke('apply', '--phase', 'prestage').exit_code == 1
    saved_site()
    assert invoke('plan', '--vid', '20', *SUBNETS).exit_code == 2  # VLAN 20 is IoT
    assert invoke('plan', '--vid', '1').exit_code == 2
    invoke('plan', *SUBNETS)
    assert invoke('apply', '--phase', 'nope').exit_code == 2
    assert invoke('verify', '--phase', 'nope').exit_code == 2
    refused = invoke('apply', '--phase', 'cutover', '--apply', '--yes')
    assert refused.exit_code == 2 and 'YES_REFUSED' in refused.stderr
    assert invoke('diff', 'pre', 'missing').exit_code == 2


def test_blocked_plan_is_reported(migrations: Path) -> None:
    snap = site(label='pre')
    second = next(d for d in snap.device if d['_id'].endswith('d02'))
    second['port_overrides'].append({'port_idx': 2, 'autoneg': False, 'speed': 100})
    SnapshotStore().save(snap)
    planned = invoke('plan', *SUBNETS)
    assert planned.exit_code == 0 and 'blocked' in planned.stderr


def test_the_whole_runbook_through_the_cli_on_the_stub(
    stub: ControllerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    tty(monkeypatch)
    taken = invoke('snapshot', '--label', 'pre')
    assert taken.exit_code == 0, taken.output
    assert 'Saved:' in taken.stdout and stub.writes == []
    assert invoke('snapshot', '--label', 'pre').exit_code == 2  # never overwritten

    flight = invoke('preflight', *SUBNETS)
    assert flight.exit_code == 0, flight.output
    assert 'preflight: WARN' in flight.stdout and stub.writes == []
    as_json = invoke('preflight', *SUBNETS, '--json')
    assert json.loads(as_json.stdout)['counts']['unprofiled_ports'] == 2

    assert invoke('plan', *SUBNETS, '--snapshot', 'pre').exit_code == 0
    declined = invoke('apply', '--phase', 'prestage', '--apply', input='n\n')
    assert declined.exit_code == 3 and stub.writes == []
    applied = invoke('apply', '--phase', 'prestage', '--apply', input='y\n')
    assert applied.exit_code == 0, applied.output
    assert 'prestage applied' in applied.stdout

    checked = invoke('verify', '--phase', 'post-prestage')
    assert checked.exit_code == 0, checked.output
    wrong_word = invoke('apply', '--phase', 'cutover', '--apply', input='y\n')
    assert wrong_word.exit_code == 3  # the cutover needs its name typed
    cut = invoke('apply', '--phase', 'cutover', '--apply', input='cutover\n')
    assert cut.exit_code == 0, cut.output
    assert 'Inform gap' in cut.stdout
    after = invoke('verify', '--phase', 'post-cutover', '--json')
    assert after.exit_code == 0, after.output
    assert json.loads(after.stdout)['status'] == 'WARN'

    assert invoke('rollback', '--phase', 'cutover', '--apply', input='cutover\n').exit_code == 0
    undone = invoke('rollback', '--phase', 'prestage', '--apply', '--yes', '--json')
    assert undone.exit_code == 0 and json.loads(undone.stdout)['ok'] is True
    assert invoke('snapshot', '--label', 'final').exit_code == 0
    same = invoke('diff', 'pre', 'final')
    assert same.exit_code == 0 and 'No difference.' in same.stdout
    changed = invoke('diff', 'pre', SnapshotStore().labels()[1], '--json')  # preflight
    assert changed.exit_code == 0 and json.loads(changed.stdout) == []
    plan = MigrationPlanStore().latest()
    assert plan.checks == {}


def test_verify_without_a_plan_runs_preflight_only(
    stub: ControllerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert invoke('verify', '--phase', 'post-cutover').exit_code == 1
    flight = invoke('verify', '--phase', 'preflight', '--json')
    assert flight.exit_code == 0, flight.output
    assert json.loads(flight.stdout)['phase'] == 'preflight'


def test_no_terminal_means_no_write(stub: ControllerStub, monkeypatch: pytest.MonkeyPatch) -> None:
    tty(monkeypatch, False)
    invoke('snapshot', '--label', 'pre')
    invoke('plan', *SUBNETS)
    result = invoke('apply', '--phase', 'prestage', '--apply')
    assert result.exit_code == 3 and stub.writes == []


def test_a_failed_step_exits_one(stub: ControllerStub, monkeypatch: pytest.MonkeyPatch) -> None:
    invoke('snapshot', '--label', 'pre')
    invoke('plan', *SUBNETS)
    stub.state.wlans[0]['name'] = 'changed'  # harmless
    stub.set_put_does_not_apply(True)
    result = invoke('apply', '--phase', 'prestage', '--apply', '--yes')
    assert result.exit_code == 1 and 'stopped at' in result.stdout


def test_a_failing_preflight_exits_one(stub: ControllerStub) -> None:
    stub.state.devices[0]['mgmt_network_id'] = stub.state.networks[0]['_id']
    result = invoke('preflight', *SUBNETS)
    assert result.exit_code == 1 and 'FAIL' in result.stdout
