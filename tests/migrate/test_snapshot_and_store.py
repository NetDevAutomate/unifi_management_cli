"""Snapshots (capture, gaps, stripping, the store, diff) and the plan store."""

from __future__ import annotations

import pytest
from collections.abc import AsyncIterator
from pathlib import Path
from tests.contract.controller_stub import ControllerStub
from tests.migrate.conftest import PARKING, TEMP, site
from unifi_mapper.core.utils.client import (
    SharedControllerClient,
    UniFiClient,
    use_shared_controller_client,
)
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.migrate.planner import plan_migration
from unifi_mapper.migrate.snapshot import (
    SnapshotStore,
    capture_snapshot,
    check_name,
    default_label,
    default_migration_dir,
    diff_snapshots,
    trim_device,
)
from unifi_mapper.migrate.spec import MigrationSpec
from unifi_mapper.migrate.store import MigrationPlanStore


@pytest.fixture
async def stub(allow_loopback: None) -> AsyncIterator[ControllerStub]:
    with ControllerStub() as running:
        yield running


async def guarded_capture(stub: ControllerStub, label: str = 'x'):  # noqa: ANN201
    shared = SharedControllerClient(stub.credentials())
    try:
        with use_shared_controller_client(shared):
            async with UniFiClient() as client:
                return await capture_snapshot(client, label=label)
    finally:
        await shared.aclose()


async def test_capture_strips_secrets_and_records_gaps(stub: ControllerStub) -> None:
    stub.state.wlans[0]['x_passphrase'] = 'not-a-real-passphrase'  # pragma: allowlist secret
    stub.set_serve_firewall(False)
    snap = await guarded_capture(stub)
    assert 'x_passphrase' not in snap.wlanconf[0]
    assert snap.stripped == ['wlanconf[0].x_passphrase']
    assert snap.firewall_policies is None and snap.firewall_zones is None
    assert [g.endpoint for g in snap.gaps] == [
        'v2 firewall-policies',
        'v2 firewall/zone',
        'v2 firewall/zones',
    ]
    assert snap.user_total == 5 and len(snap.user) == 4  # fixed-IP entries only
    assert 'rx_bytes' not in snap.device[0]['port_table'][0]  # trimmed to the VLAN/link keys
    assert 'poe_good' in snap.device[0]['port_table'][0]
    assert stub.writes == []


async def test_capture_uses_only_gets_under_the_guard(stub: ControllerStub) -> None:
    await guarded_capture(stub)
    assert {m for m, _ in stub.reads} == {'GET'}
    shared = SharedControllerClient(stub.credentials())
    try:
        with use_shared_controller_client(shared):
            async with UniFiClient() as client:
                with pytest.raises(ReadOnlyViolation):
                    await client.put(client.build_path('rest/wlanconf/x'), {})
    finally:
        await shared.aclose()


async def test_a_missing_required_read_fails_the_capture(stub: ControllerStub) -> None:
    class Broken(UniFiClient):
        async def get(self, path: str, **params: object) -> object:
            if path.endswith('rest/networkconf'):
                raise ToolError('HTTP 500', 'API_ERROR')
            return await super().get(path, **params)

    async with Broken(stub.credentials()) as client:
        with pytest.raises(ToolError):
            await capture_snapshot(client, label='x')


def test_the_store_never_overwrites_and_finds_the_latest(tmp_path: Path) -> None:
    store = SnapshotStore(base=tmp_path)
    first = site(label='a', captured_at='2026-11-17T09:00:00+00:00')
    second = site(label='b', captured_at='2026-11-17T10:00:00+00:00')
    path = store.save(first)
    store.save(second)
    with pytest.raises(FileExistsError):
        store.save(first)
    assert store.labels() == ['a', 'b']
    assert store.latest().label == 'b'
    assert store.load(str(path)).label == 'a'
    with pytest.raises(FileNotFoundError):
        store.load('missing')
    (store.directory / 'snapshot-junk.json').write_text('{not json')
    assert store.labels() == ['a', 'b']
    with pytest.raises(FileNotFoundError):
        SnapshotStore('other', base=tmp_path).latest()
    assert SnapshotStore('other', base=tmp_path).labels() == []


def test_names_are_never_paths() -> None:
    for bad in ('../x', 'a/b', '', '.hidden'):
        with pytest.raises(ValueError):
            check_name(bad, 'label')
    assert default_label('pre').startswith('pre-')
    assert default_label().count('-') == 1


def test_the_migration_dir_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv('UNIFI_MIGRATION_DIR', str(tmp_path))
    assert default_migration_dir() == tmp_path
    monkeypatch.setenv('UNIFI_MIGRATION_DIR', ' ')
    assert default_migration_dir().name == 'migrations'


def test_trim_device_keeps_the_migration_keys() -> None:
    trimmed = trim_device(
        {'_id': 'd', 'x_secret': 's', 'port_table': [{'port_idx': 1, 'rx_bytes': 9}]}
    )
    assert trimmed == {'_id': 'd', 'port_table': [{'port_idx': 1}]}


def test_diff_names_every_change() -> None:
    a, b = site(), site()
    b.networkconf[0]['name'] = 'Default-stub'
    b.networkconf.append({'_id': 'new', 'name': 'Home'})
    b.wlanconf.pop()
    b.device[0]['port_overrides'][0]['portconf_id'] = 'p'
    rows = {(r['collection'], r['change']): r for r in diff_snapshots(a, b)}
    assert rows[('networkconf', 'changed')]['fields'] == {'name': ['Home LAN', 'Default-stub']}
    assert rows[('networkconf', 'added')]['name'] == 'Home'
    assert rows[('wlanconf', 'removed')]['name'] == 'IoT WiFi'
    assert ('device', 'changed') in rows
    assert diff_snapshots(a, site()) == []


def test_the_plan_store(tmp_path: Path) -> None:
    store = MigrationPlanStore(base=tmp_path)
    with pytest.raises(FileNotFoundError):
        store.latest()
    assert store.ids() == []
    plan = plan_migration(site(), MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING))
    store.save(plan)
    assert store.ids() == [plan.id] and store.resolve(None).id == plan.id
    with pytest.raises(ValueError):
        store.load('plan-../../x')
    with pytest.raises(FileNotFoundError):
        store.load('mig-20261117T000000-abcd')
    store.claim(plan.id)
    with pytest.raises(FileExistsError):
        store.claim(plan.id)
    store.release(plan.id)
    store.release(plan.id)
    assert store.audit_path().name == 'writes.jsonl'
