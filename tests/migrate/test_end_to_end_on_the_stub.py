"""The whole runbook on the localhost stub, forward and back: the proof that it is reversible.

snapshot -> preflight -> plan -> apply prestage -> verify post-prestage -> apply cutover ->
verify post-cutover -> rollback cutover -> rollback prestage -> a final snapshot whose
networks, profiles, WLANs, settings, fixed IPs, zones and every device's port overrides are
field-identical to the first. Reads go through the shared read-only guarded client (the CLI's
path); writes through a fresh client on explicit credentials pointed at the stub. The stub
enforces the controller's network rules (no overlapping subnet, name or VLAN id), so the
naive orders are shown to fail here too.
"""

from __future__ import annotations

import pytest
from collections.abc import AsyncIterator
from tests.contract.controller_stub import API, ControllerStub
from tests.migrate.conftest import PARKING, SRC, TEMP
from typing import Any
from unifi_mapper.core.utils.client import (
    SharedControllerClient,
    UniFiClient,
    use_shared_controller_client,
)
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.migrate.apply import apply_phase, rollback_phase
from unifi_mapper.migrate.plan import Phase, StepStatus
from unifi_mapper.migrate.planner import plan_migration
from unifi_mapper.migrate.snapshot import Snapshot, SnapshotStore, capture_snapshot
from unifi_mapper.migrate.spec import MigrationSpec
from unifi_mapper.migrate.store import MigrationPlanStore
from unifi_mapper.migrate.validate import post_cutover, post_prestage, preflight, record
from unifi_mapper.ports.apply import Decision


pytestmark = [pytest.mark.usefixtures('allow_loopback'), pytest.mark.contract]

SPEC = MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING)
#: Keys the controller (or the stub) rewrites on its own: not the migration's to restore.
VOLATILE = {'cfgversion'}


@pytest.fixture
async def stub() -> AsyncIterator[ControllerStub]:
    with ControllerStub() as running:
        yield running


async def capture(stub: ControllerStub, label: str) -> Snapshot:
    """A snapshot through the guarded shared client, as the CLI takes one."""
    writes = list(stub.writes)
    shared = SharedControllerClient(stub.credentials())
    try:
        with use_shared_controller_client(shared):
            async with UniFiClient() as client:
                snap = await capture_snapshot(client, label=label)
    finally:
        await shared.aclose()
    assert stub.writes == writes, 'a snapshot wrote to the controller'
    return snap


def writer(stub: ControllerStub):  # noqa: ANN201 - a client factory
    return lambda: UniFiClient(stub.credentials())


class Accept:
    """A confirmer that says yes and remembers what it was shown."""

    def __init__(self) -> None:
        self.shown: list[tuple[str, str, int]] = []

    async def __call__(self, plan: Any, phase: Phase, steps: list[Any], action: str) -> Decision:
        self.shown.append((phase.value, action, len(steps)))
        return Decision.ACCEPTED


def comparable(snap: Snapshot) -> dict[str, Any]:
    def by_id(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {str(r.get('_id')): {k: v for k, v in r.items() if k not in VOLATILE} for r in rows}

    return {
        'networkconf': by_id(snap.networkconf),
        'portconf': by_id(snap.portconf),
        'wlanconf': by_id(snap.wlanconf),
        'setting': by_id(snap.setting),
        'user': by_id(snap.user),
        'zones': by_id(snap.firewall_zones or []),
        'overrides': {str(d['_id']): d.get('port_overrides') for d in snap.device},
    }


async def test_the_runbook_runs_forward_and_rolls_back_to_an_identical_site(
    stub: ControllerStub,
) -> None:
    snapshots, plans = SnapshotStore(), MigrationPlanStore()
    pre = await capture(stub, 'pre')
    snapshots.save(pre)
    assert pre.gaps == [] and pre.controller_version == '9.5.21'

    report = preflight(pre, SPEC, addresses=['198.51.100.200'])
    assert report.status != 'FAIL', [c for c in report.checks if c.status == 'FAIL']

    plan = plan_migration(snapshots.load('pre'), SPEC)
    plans.save(plan)
    confirm = Accept()

    result = await apply_phase(plan.id, Phase.PRESTAGE, confirm, client_factory=writer(stub))
    assert result.ok, result
    assert confirm.shown == [('prestage', 'apply', len(plan.phase_steps(Phase.PRESTAGE)))]
    assert stub.writes[0] == ('POST', f'{API}/rest/networkconf')

    # The cutover waits for the post-prestage check.
    with pytest.raises(ToolError) as gate:
        await apply_phase(plan.id, Phase.CUTOVER, confirm, client_factory=writer(stub))
    assert gate.value.error_code == 'PHASE_GATE'

    plan = plans.load(plan.id)
    checked = post_prestage(await capture(stub, 'post-prestage'), plan)
    assert checked.status == 'PASS', [c for c in checked.checks if c.status != 'PASS']
    record(plan, checked, 'now')
    plans.save(plan)

    result = await apply_phase(plan.id, Phase.CUTOVER, confirm, client_factory=writer(stub))
    assert result.ok, result
    assert result.inform_gap_s is not None and result.inform_gap_s >= 0
    plan = plans.load(plan.id)
    park, promote = plan.phase_steps(Phase.CUTOVER)[:2]
    assert result.done[:2] == [park.id, promote.id]
    assert all(
        s.status is StepStatus.DONE for s in plan.phase_steps(Phase.CUTOVER) if not s.manual
    )

    after = await capture(stub, 'post-cutover')
    checked = post_cutover(after, plan)
    assert checked.status != 'FAIL', [c for c in checked.checks if c.status == 'FAIL']
    target = next(n for n in after.networkconf if n.get('name') == 'Home')
    assert target['ip_subnet'] == '192.0.2.1/26' and target['vlan'] == 125
    assert all(c['network_id'] == target['_id'] for c in after.sta)

    undo = await rollback_phase(plan.id, Phase.CUTOVER, confirm, client_factory=writer(stub))
    assert undo.ok, undo
    assert undo.inform_gap_s is not None
    undo = await rollback_phase(plan.id, Phase.PRESTAGE, confirm, client_factory=writer(stub))
    assert undo.ok, undo
    assert stub.writes[-1][0] == 'DELETE'

    final = await capture(stub, 'final')
    assert comparable(final) == comparable(pre)
    assert all(c['network_id'] == SRC for c in final.sta)
    plan = plans.load(plan.id)
    assert plan.checks == {}
    assert {s.status for s in plan.steps if not s.manual} == {StepStatus.ROLLED_BACK}


async def test_the_naive_orders_fail_on_the_stub(stub: ControllerStub) -> None:
    async with UniFiClient(stub.credentials()) as client:
        networks = client.build_path('rest/networkconf')
        home = {'name': 'Home', 'vlan': 125, 'vlan_enabled': True, 'purpose': 'corporate'}
        for body, error in (
            ({**home, 'ip_subnet': '192.0.2.1/26'}, 'IpSubnetOverlap'),  # final subnet first
            ({**home, 'ip_subnet': TEMP, 'vlan': 20}, 'VlanUsed'),
            ({**home, 'ip_subnet': TEMP, 'name': 'IoT'}, 'NetworkNameExists'),
            ({**home, 'ip_subnet': TEMP, 'dhcpd_start': '192.0.2.10'}, 'DhcpRangeOutside'),
        ):
            with pytest.raises(ToolError, match=error):
                await client.post(networks, body)
        created = await client.post(networks, {**home, 'ip_subnet': TEMP})
        target = created[0]['_id']
        with pytest.raises(ToolError, match='IpSubnetOverlap'):  # promote before park
            await client.put(f'{networks}/{target}', {'ip_subnet': '192.0.2.1/26'})
        with pytest.raises(ToolError, match='VlanNotAllowed'):  # re-tag the default in place
            await client.put(f'{networks}/{SRC}', {'vlan_enabled': True, 'vlan': 125})
        with pytest.raises(ToolError, match='NoDelete'):
            await client.delete(f'{networks}/{SRC}')


async def test_promote_before_park_stops_at_the_first_step_and_writes_nothing_else(
    stub: ControllerStub,
) -> None:
    plans = MigrationPlanStore()
    plan = plan_migration(await capture(stub, 'pre'), SPEC)
    plans.save(plan)
    assert (await apply_phase(plan.id, Phase.PRESTAGE, Accept(), client_factory=writer(stub))).ok
    plan = plans.load(plan.id)
    record(plan, post_prestage(await capture(stub, 'mid'), plan), 'now')
    assert plan.checks['post-prestage'].status == 'PASS'
    cutover = plan.phase_steps(Phase.CUTOVER)
    park, promote = cutover[0], cutover[1]
    i, j = plan.steps.index(park), plan.steps.index(promote)
    plan.steps[i], plan.steps[j] = promote, park  # the naive order
    plans.save(plan)
    stub.clear()
    result = await apply_phase(plan.id, Phase.CUTOVER, Accept(), client_factory=writer(stub))
    assert not result.ok
    assert result.failed_step == promote.id and result.error_code == 'API_ERROR'
    assert 'IpSubnetOverlap' in (result.error or '')
    assert [m for m, _ in stub.writes] == ['PUT']  # the refused promote, nothing after it
    plan = plans.load(plan.id)
    assert plan.step(promote.id).status is StepStatus.FAILED
    assert plan.step(park.id).status is StepStatus.PENDING
