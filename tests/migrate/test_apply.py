"""apply_phase / rollback_phase: every gate, stale, verify-failed, stop-at-first-failure, resume.

The writes go to the localhost stub (``allow_loopback``) through a client built on the stub's
explicit credentials; nothing here can reach another address.
"""

from __future__ import annotations

import json
import pytest
from collections.abc import AsyncIterator
from tests.contract.controller_stub import ControllerStub
from tests.migrate.conftest import IOT, PARKING, SRC, SWITCH_2, TEMP, site
from typing import Any
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.migrate import apply as apply_module
from unifi_mapper.migrate.apply import (
    StepFailed,
    apply_phase,
    default_write_client,
    device_body,
    find_target,
    rollback_phase,
)
from unifi_mapper.migrate.plan import CheckRecord, MigrationPlan, Phase, StepStatus
from unifi_mapper.migrate.planner import plan_migration
from unifi_mapper.migrate.spec import MigrationSpec
from unifi_mapper.migrate.store import MigrationPlanStore
from unifi_mapper.ports.apply import Decision


pytestmark = pytest.mark.usefixtures('allow_loopback')
SPEC = MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING)


class Confirm:
    def __init__(self, decision: Decision = Decision.ACCEPTED) -> None:
        self.decision = decision
        self.calls: list[tuple[str, str, int]] = []

    async def __call__(self, plan: Any, phase: Phase, steps: list[Any], action: str) -> Decision:
        self.calls.append((phase.value, action, len(steps)))
        return self.decision


@pytest.fixture
async def stub() -> AsyncIterator[ControllerStub]:
    with ControllerStub() as running:
        yield running


@pytest.fixture
def store() -> MigrationPlanStore:
    return MigrationPlanStore()


def stored(store: MigrationPlanStore, **kwargs: Any) -> MigrationPlan:
    plan = plan_migration(site(**kwargs), SPEC)
    store.save(plan)
    return plan


def writer(stub: ControllerStub):  # noqa: ANN201
    return lambda: UniFiClient(stub.credentials())


def passed(store: MigrationPlanStore, plan_id: str, *checks: str) -> None:
    plan = store.load(plan_id)
    for name in checks:
        plan.checks[name] = CheckRecord(at='now', status='PASS')
    store.save(plan)


async def through_prestage(stub: ControllerStub, store: MigrationPlanStore) -> MigrationPlan:
    plan = stored(store)
    result = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert result.ok, result
    passed(store, plan.id, 'post-prestage')
    return store.load(plan.id)


async def test_yes_is_refused_for_the_cutover_and_its_rollback(store: MigrationPlanStore) -> None:
    plan = stored(store)
    for run in (apply_phase, rollback_phase):
        with pytest.raises(ToolError) as refused:
            await run(plan.id, Phase.CUTOVER, Confirm(), assume_yes=True)
        assert refused.value.error_code == 'YES_REFUSED'
    assert not store.lock_path(plan.id).exists()


async def test_yes_skips_the_question_for_prestage(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    confirm = Confirm(Decision.DECLINED)
    result = await apply_phase(
        plan.id, Phase.PRESTAGE, confirm, client_factory=writer(stub), assume_yes=True
    )
    assert result.ok and confirm.calls == []
    assert result.manual == [s.id for s in plan.phase_steps(Phase.PRESTAGE) if s.manual]


@pytest.mark.parametrize(
    ('decision', 'code'),
    [(Decision.DECLINED, 'APPLY_DECLINED'), (Decision.UNAVAILABLE, 'CONFIRMATION_UNAVAILABLE')],
)
async def test_no_yes_writes_nothing_and_releases_the_claim(
    stub: ControllerStub, store: MigrationPlanStore, decision: Decision, code: str
) -> None:
    plan = stored(store)
    with pytest.raises(ToolError) as refused:
        await apply_phase(plan.id, Phase.PRESTAGE, Confirm(decision), client_factory=writer(stub))
    assert refused.value.error_code == code
    assert stub.requests == []
    assert not store.lock_path(plan.id).exists()


async def test_a_held_claim_refuses_a_second_run(store: MigrationPlanStore) -> None:
    plan = stored(store)
    store.claim(plan.id)
    with pytest.raises(ToolError) as busy:
        await apply_phase(plan.id, Phase.PRESTAGE, Confirm())
    assert busy.value.error_code == 'PLAN_BUSY'
    assert str(store.lock_path(plan.id)) in (busy.value.suggestion or '')
    assert store.lock_path(plan.id).exists()  # the other holder's lock is left alone


async def test_a_missing_plan(store: MigrationPlanStore) -> None:
    with pytest.raises(ToolError) as missing:
        await apply_phase(None, Phase.PRESTAGE, Confirm())
    assert missing.value.error_code == 'PLAN_NOT_FOUND'
    with pytest.raises(ToolError):
        await apply_phase('../etc', Phase.PRESTAGE, Confirm())


async def test_a_blocked_step_refuses_the_phase(store: MigrationPlanStore) -> None:
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_overrides'].append({'port_idx': 2, 'autoneg': False, 'speed': 100})
    plan = plan_migration(snap, SPEC)
    store.save(plan)
    with pytest.raises(ToolError) as blocked:
        await apply_phase(plan.id, Phase.PRESTAGE, Confirm())
    assert blocked.value.error_code == 'PLAN_BLOCKED'


async def test_the_cutover_waits_for_prestage_and_its_check(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    with pytest.raises(ToolError, match='prestage is pending'):
        await apply_phase(plan.id, Phase.CUTOVER, Confirm())
    await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    with pytest.raises(ToolError, match='post-prestage has not been run'):
        await apply_phase(plan.id, Phase.CUTOVER, Confirm())
    failed = store.load(plan.id)
    failed.checks['post-prestage'] = CheckRecord(at='now', status='FAIL')
    store.save(failed)
    with pytest.raises(ToolError, match='FAIL rows'):
        await apply_phase(plan.id, Phase.CUTOVER, Confirm())


async def test_a_stale_step_stops_the_run_and_a_rerun_resumes(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = await through_prestage(stub, store)
    stub.state.wlans[0]['networkconf_id'] = IOT  # someone moved the SSID meanwhile
    stub.clear()
    result = await apply_phase(plan.id, Phase.CUTOVER, Confirm(), client_factory=writer(stub))
    wlan = next(s for s in plan.steps if s.kind == 'repoint-wlan')
    assert not result.ok and result.failed_step == wlan.id and result.error_code == 'STEP_STALE'
    assert all('wlanconf' not in path for _, path in stub.writes)
    plan = store.load(plan.id)
    assert plan.step(wlan.id).status is StepStatus.FAILED
    later = plan.steps[plan.steps.index(plan.step(wlan.id)) + 1]
    assert later.status is StepStatus.PENDING
    assert plan.inform_gap_s is None or plan.inform_gap_s >= 0
    sent = len(stub.writes)

    stub.state.wlans[0]['networkconf_id'] = SRC
    stub.clear()
    again = await apply_phase(plan.id, Phase.CUTOVER, Confirm(), client_factory=writer(stub))
    assert again.ok, again
    assert again.done[0] == wlan.id  # park and promote were not sent again
    assert all('networkconf' not in path for _, path in stub.writes)
    assert sent > 0


async def test_a_write_that_does_not_land_is_verify_failed_and_rolls_back(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    stub.set_put_does_not_apply(True)
    result = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    first_put = next(s for s in plan.phase_steps(Phase.PRESTAGE) if s.target.method == 'PUT')
    assert not result.ok and result.error_code == 'STEP_VERIFY_FAILED'
    assert result.failed_step == first_put.id
    assert len(result.done) == 1  # create-network
    stub.set_put_does_not_apply(False)
    undo = await rollback_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert undo.ok, undo
    assert undo.unchanged == [first_put.id]  # it never landed: nothing to undo
    assert [m for m, _ in stub.writes][-1] == 'DELETE'
    assert not any(n.get('name') == 'Home' for n in stub.state.networks)


async def test_rollback_waits_for_later_phases(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = await through_prestage(stub, store)
    assert (await apply_phase(plan.id, Phase.CUTOVER, Confirm(), client_factory=writer(stub))).ok
    with pytest.raises(ToolError) as gate:
        await rollback_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert gate.value.error_code == 'PHASE_GATE'
    with pytest.raises(ToolError, match='cutover has already run'):
        await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))


async def test_cleanup_with_only_manual_items_is_a_noop(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = await through_prestage(stub, store)
    assert (await apply_phase(plan.id, Phase.CUTOVER, Confirm(), client_factory=writer(stub))).ok
    passed(store, plan.id, 'post-cutover')
    confirm = Confirm()
    result = await apply_phase(plan.id, Phase.CLEANUP, confirm, client_factory=writer(stub))
    assert result.noop and confirm.calls == [] and len(result.manual) == 1


async def test_cleanup_deletes_and_renames_then_rolls_back(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = plan_migration(site(), SPEC, include_deletes=True, include_renames=True)
    store.save(plan)
    assert (await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))).ok
    passed(store, plan.id, 'post-prestage')
    assert (await apply_phase(plan.id, Phase.CUTOVER, Confirm(), client_factory=writer(stub))).ok
    passed(store, plan.id, 'post-cutover')
    names_before = {p['name'] for p in stub.state.profiles}
    result = await apply_phase(
        plan.id, Phase.CLEANUP, Confirm(), client_factory=writer(stub), assume_yes=True
    )
    assert result.ok, result
    names = {p['name'] for p in stub.state.profiles}
    assert 'Trunk VLAN 125 Home Auto' in names and 'Trunk VLAN 1 Home 1 Gbps' not in names
    undo = await rollback_phase(plan.id, Phase.CLEANUP, Confirm(), client_factory=writer(stub))
    assert undo.ok, undo
    assert {p['name'] for p in stub.state.profiles} == names_before


async def test_an_edited_plan_is_refused_as_corrupt(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    path = store.path(plan.id)
    data = json.loads(path.read_text())
    create = next(s for s in data['steps'] if s['kind'] == 'create-network')
    create['before'] = {'name': 'something else'}
    path.write_text(json.dumps(data))
    result = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert not result.ok and result.error_code == 'PLAN_CORRUPT'
    assert stub.writes == []


async def test_an_ambiguous_target_stops_before_any_write(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    stub.state.networks.append(
        {'_id': 'x' * 24, 'name': 'Home', 'vlan': 126, 'vlan_enabled': True}
    )
    result = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert not result.ok and result.error_code == 'TARGET_AMBIGUOUS'
    assert stub.writes == []


async def test_a_step_already_in_place_is_not_sent_again(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    assert (await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))).ok
    reset = store.load(plan.id)
    for step in reset.phase_steps(Phase.PRESTAGE):
        if not step.manual:
            step.status = StepStatus.PENDING
    store.save(reset)
    stub.clear()
    again = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert (
        again.ok
        and again.done == []
        and len(again.unchanged) == len(reset.phase_steps(Phase.PRESTAGE)) - 3
    )
    assert stub.writes == []


async def test_an_unexpected_error_marks_the_step_failed_and_releases_the_claim(
    stub: ControllerStub, store: MigrationPlanStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = stored(store)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError('bug')

    monkeypatch.setattr(apply_module._Live, 'read', boom)
    with pytest.raises(RuntimeError):
        await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    saved = store.load(plan.id)
    assert any(s.status is StepStatus.FAILED for s in saved.steps)
    assert not store.lock_path(plan.id).exists()


async def test_a_controller_error_is_a_failed_step(
    stub: ControllerStub, store: MigrationPlanStore
) -> None:
    plan = stored(store)
    stub.state.networks.append(
        {'_id': 'y' * 24, 'name': 'Blocker', 'ip_subnet': TEMP, 'purpose': 'corporate'}
    )
    result = await apply_phase(plan.id, Phase.PRESTAGE, Confirm(), client_factory=writer(stub))
    assert not result.ok and result.error_code == 'API_ERROR'
    assert 'IpSubnetOverlap' in (result.error or '')
    lines = (store.audit_path()).read_text().splitlines()
    assert json.loads(lines[-1])['outcome'] == 'error'


async def test_the_default_write_client_is_built_on_explicit_credentials(
    stub: ControllerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def creds() -> Any:
        return stub.credentials()

    monkeypatch.setattr(apply_module, 'get_credentials', creds)
    client = await default_write_client()
    assert client._explicit_credentials  # noqa: SLF001 - the property the guard test pins


def test_device_body_keeps_other_ports_and_removes_on_none() -> None:
    device = {
        '_id': 'd',
        'mac': 'm',
        'cfgversion': 'v',
        'port_overrides': [
            {'port_idx': 1, 'name': 'keep', 'portconf_id': 'a'},
            {'port_idx': 2, 'portconf_id': 'b', 'native_networkconf_id': 'n'},
        ],
    }
    body = device_body(
        device,
        {
            'port_overrides': {
                '1': None,
                '2': {'native_networkconf_id': None},
                '3': {'portconf_id': 'c'},
            }
        },
    )
    assert body['cfgversion'] == 'v'
    assert body['port_overrides'] == [
        {'port_idx': 2, 'portconf_id': 'b'},
        {'port_idx': 3, 'setting_preference': 'manual', 'portconf_id': 'c'},
    ]
    assert device['port_overrides'][0]['name'] == 'keep'  # the live record is not mutated


def test_find_target_by_name_and_vid() -> None:
    plan = plan_migration(site(), SPEC)
    home = {'_id': 't', 'name': 'Home', 'vlan': 125, 'vlan_enabled': True}
    assert find_target([home], plan.spec) == home
    assert find_target([], plan.spec) is None
    with pytest.raises(StepFailed):
        find_target([home, {**home, '_id': 'u'}], plan.spec)
    with pytest.raises(StepFailed):
        find_target([{**home, 'vlan': 7}], plan.spec)
