"""``apply_port_plan``: the only controller write, gated five ways before it happens."""

from __future__ import annotations

import asyncio
import httpx
import json
import pytest
from collections.abc import Callable
from pathlib import Path
from tests.fake_controller import API, CREDENTIALS, FakeController, legacy, serving
from tests.ports.conftest import ACCESS_HOME, SWITCH_ID, SWITCH_MAC, TRUNK_ALL, Site
from typing import Any
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.ports.apply import (
    APPLY_DECLINED,
    ELICITATION_UNAVAILABLE,
    HELD_CONFIG_BLOCKED,
    PLAN_ALREADY_USED,
    PLAN_NOT_FOUND,
    PLAN_STALE,
    VERIFY_FAILED,
    Decision,
    apply_port_plan,
)
from unifi_mapper.ports.held import HeldPorts
from unifi_mapper.ports.overrides import merge_port_override
from unifi_mapper.ports.plan import PlanStatus, PortPlanStore
from unifi_mapper.ports.planner import plan_port_change


DEVICE_PATH = f'{API}/rest/device/{SWITCH_ID}'


class Confirmer:
    """Scripted confirmer; records what it was shown."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.shown: list[dict[str, Any]] = []

    async def __call__(self, plan: Any, summary: dict[str, Any]) -> Decision:
        self.shown.append(summary)
        return self.decision


def writer(controller: FakeController):  # noqa: ANN201 - a factory of unguarded clients
    """The write client factory apply would build: explicit credentials, no read-only guard."""

    def factory() -> UniFiClient:
        return UniFiClient(CREDENTIALS, transport=controller)

    return factory


async def make_plan(controller: FakeController, store: PortPlanStore, **kw: Any) -> str:
    held = kw.pop('held', HeldPorts(()))
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC, kw.pop('port', 4), store=store, held=held, **kw
        )
    return result['plan_id']


def write_requests(controller: FakeController) -> list[tuple[str, str]]:
    return [c for c in controller.calls if c[0] != 'GET']


# --- the happy path ------------------------------------------------------------------


async def test_apply_assigns_existing_profile_and_verifies(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    confirmer = Confirmer(Decision.ACCEPTED)
    audit = tmp_path / 'writes.jsonl'
    result = await apply_port_plan(
        plan_id, confirmer, store=store, client_factory=writer(controller), audit_path=audit
    )
    assert result['applied'] is True
    assert result['profile_id'] == TRUNK_ALL
    assert write_requests(controller) == [
        ('PUT', f'/proxy/network/api/s/default/rest/device/{SWITCH_ID}')
    ]
    put = site.puts[0]
    assert put['_id'] == SWITCH_ID and put['mac'] == SWITCH_MAC and put['cfgversion'] == 'abc123'
    by_idx = {o['port_idx']: o for o in put['port_overrides']}
    assert by_idx[4]['portconf_id'] == TRUNK_ALL
    # I4: the other two overrides are field-identical, including the held port's forced speed
    assert by_idx[1] == Site().device['port_overrides'][0]
    assert by_idx[5] == Site().device['port_overrides'][2]
    assert store.load(plan_id).status is PlanStatus.APPLIED
    rollback = store.load(result['rollback_plan_id'])
    assert rollback.profile.existing_id == ACCESS_HOME and rollback.rollback_of == plan_id
    assert result['cli_rollback'] == f'unifi-mapper ports apply --plan {rollback.id}'
    lines = [json.loads(line) for line in audit.read_text().splitlines()]
    assert lines[-1]['plan_id'] == plan_id and lines[-1]['outcome'] == 'applied'
    assert lines[-1]['requests'] == [
        ['PUT', f'/proxy/network/api/s/default/rest/device/{SWITCH_ID}']
    ]
    # the confirmation showed the diff and the switch
    assert confirmer.shown[0]['diff'] == store.load(plan_id).diff()
    assert confirmer.shown[0]['switch'] == 'Desk Switch 5-port'


async def test_apply_creates_the_profile_first_then_pins_its_id(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(
        controller, store, native_network='Home LAN', tagged_networks=['255', '10']
    )
    result = await apply_port_plan(
        plan_id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w.jsonl',
    )
    assert [m for m, _ in write_requests(controller)] == ['POST', 'PUT']
    assert site.posts[0]['name'] == 'trunk-home-lan-n1-t10-255'
    assert result['profile_id'] == 'prof-new-1' and result['profile_created'] is True
    target = next(o for o in site.puts[0]['port_overrides'] if o['port_idx'] == 4)
    assert target['portconf_id'] == 'prof-new-1'
    assert site.device['port_overrides'][1]['portconf_id'] == 'prof-new-1'


# --- the gates, in order ---------------------------------------------------------------


async def test_unknown_or_used_plan_is_refused_before_any_request(
    controller: FakeController, store: PortPlanStore, tmp_path: Path
) -> None:
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            'port-20260101T000000-dead',
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == PLAN_NOT_FOUND
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    store.mark(store.load(plan_id), PlanStatus.APPLIED)
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == PLAN_ALREADY_USED
    assert write_requests(controller) == []


async def test_held_port_is_blocked_unless_the_plan_allows_it(
    controller: FakeController, store: PortPlanStore, tmp_path: Path, held_port_5: HeldPorts
) -> None:
    plan_id = await make_plan(controller, store, port=5, profile_id=ACCESS_HOME, held=held_port_5)
    confirmer = Confirmer(Decision.ACCEPTED)
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            confirmer,
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == HELD_CONFIG_BLOCKED
    assert confirmer.shown == []  # refused before the human was even asked
    assert write_requests(controller) == []

    allowed = await make_plan(
        controller, store, port=5, profile_id=ACCESS_HOME, held=held_port_5, allow_held=True
    )
    result = await apply_port_plan(
        allowed,
        confirmer,
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w',
    )
    assert result['applied'] is True
    assert confirmer.shown[0]['held'] is True


@pytest.mark.parametrize(
    ('decision', 'code'),
    [(Decision.DECLINED, APPLY_DECLINED), (Decision.UNAVAILABLE, ELICITATION_UNAVAILABLE)],
)
async def test_no_confirmation_means_no_write(
    controller: FakeController, store: PortPlanStore, tmp_path: Path, decision: Decision, code: str
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(decision),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == code
    assert f'unifi-mapper ports apply --plan {plan_id}' in (exc.value.suggestion or '')
    assert write_requests(controller) == []
    assert store.load(plan_id).status is PlanStatus.PLANNED


async def test_stale_plan_is_refused_when_the_device_moved_on(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    # someone changes port 5 between plan and apply
    site.device['port_overrides'] = merge_port_override(
        site.device['port_overrides'], 5, {'portconf_id': ACCESS_HOME}
    )
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == PLAN_STALE
    assert write_requests(controller) == []
    assert store.load(plan_id).status is PlanStatus.SUPERSEDED


async def test_verify_failure_marks_plan_failed_and_is_audited(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    # the controller accepts the PUT but does not actually change anything
    site.put_response = httpx.Response(200, json=legacy([site.device]))
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    assert exc.value.error_code == VERIFY_FAILED
    assert store.load(plan_id).status is PlanStatus.FAILED
    assert json.loads(audit.read_text().splitlines()[-1])['outcome'] == 'verify_failed'


async def test_controller_error_on_put_marks_failed(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    site.put_response = httpx.Response(
        400, json={'meta': {'rc': 'error', 'msg': 'api.err.Invalid'}}
    )
    with pytest.raises(ToolError):
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert store.load(plan_id).status is PlanStatus.FAILED


# --- C1: the default (shared, guarded) client can never do this ------------------------


async def test_default_client_refuses_the_write_the_apply_client_makes(
    controller: FakeController, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)

    def guarded_factory() -> UniFiClient:
        return UniFiClient()  # borrows the shared read-only client

    async with serving(controller):
        with pytest.raises(ReadOnlyViolation):
            await apply_port_plan(
                plan_id,
                Confirmer(Decision.ACCEPTED),
                store=store,
                client_factory=guarded_factory,
                audit_path=tmp_path / 'w',
            )
    assert write_requests(controller) == []
    assert store.load(plan_id).status is PlanStatus.FAILED


async def test_default_factory_builds_a_fresh_client_with_explicit_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unifi_mapper.ports import apply as apply_mod

    async def fake_credentials() -> Any:
        return CREDENTIALS

    monkeypatch.setattr(apply_mod, 'get_credentials', fake_credentials)
    client = await apply_mod.default_write_client()
    assert isinstance(client, UniFiClient)
    assert client._explicit_credentials is True  # never borrows the shared guarded client


# --- the rollback plan (found by the 2026-11-15 review council) --------------------------


async def test_rollback_of_a_created_profile_plan_carries_the_real_id_and_applies(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    """The stored forward plan keeps the placeholder id; its rollback must not."""
    plan_id = await make_plan(
        controller, store, native_network='Home LAN', tagged_networks=['255', '10']
    )
    result = await apply_port_plan(
        plan_id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w.jsonl',
    )
    rollback = store.load(result['rollback_plan_id'])
    target = next(e for e in rollback.before_overrides if e['port_idx'] == 4)
    assert target['portconf_id'] == 'prof-new-1'
    from unifi_mapper.ports.overrides import fingerprint

    assert rollback.baseline_fingerprint == fingerprint(site.device['port_overrides'])

    undone = await apply_port_plan(
        rollback.id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w.jsonl',
    )
    assert undone['applied'] is True
    assert site.device['port_overrides'][1]['portconf_id'] == ACCESS_HOME
    assert len(site.posts) == 1, 'rollback never creates or deletes a profile'


async def test_rollback_plan_is_saved_before_the_put_so_a_failed_verify_still_has_one(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    site.put_response = httpx.Response(200, json=legacy([site.device]))
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    assert exc.value.error_code == VERIFY_FAILED
    record = json.loads(audit.read_text().splitlines()[-1])
    rollback = store.load(record['rollback_plan_id'])
    assert rollback.after_overrides == store.load(plan_id).before_overrides
    assert rollback.status is PlanStatus.PLANNED


async def test_no_rollback_plan_is_saved_when_the_profile_post_fails(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(
        controller, store, native_network='Home LAN', tagged_networks=['255']
    )
    site.post_response = httpx.Response(500, json={'meta': {'rc': 'error', 'msg': 'api.err'}})
    with pytest.raises(Exception):  # noqa: B017 - any controller error; the point is the store
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w.jsonl',
        )
    assert [p.id for p in store.list()] == [plan_id]


async def test_put_failure_after_profile_create_records_the_orphan_and_the_rollback(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    """Council Q1.7/Q1.8: an error after requests were sent must name what to clean up."""
    plan_id = await make_plan(
        controller, store, native_network='Home LAN', tagged_networks=['255']
    )
    site.put_response = httpx.Response(500, json={'meta': {'rc': 'error', 'msg': 'api.err'}})
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(Exception):  # noqa: B017 - the controller error type is not the point
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    record = json.loads(audit.read_text().splitlines()[-1])
    assert record['outcome'] == 'error'
    assert record['created_profile_id'] == 'prof-new-1'
    # Both were sent; the PUT is recorded when it leaves, not when it is answered, so a
    # lost response (Q1.7) and a refused one both show it.
    assert record['requests'] == [['POST', f'{API}/rest/portconf'], ['PUT', DEVICE_PATH]]
    assert store.load(record['rollback_plan_id']).status is PlanStatus.PLANNED
    assert store.load(plan_id).status is PlanStatus.FAILED


async def test_noop_plan_is_consumed_without_asking_or_writing(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    """Council (Grok Q1.1): a whole-array PUT provisions the switch even when nothing changes."""
    plan_id = await make_plan(controller, store, profile_id=ACCESS_HOME)  # port 4 already there
    assert store.load(plan_id).diff() == []
    confirmer = Confirmer(Decision.ACCEPTED)
    result = await apply_port_plan(
        plan_id,
        confirmer,
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w.jsonl',
    )
    assert result['applied'] is False and result['noop'] is True
    assert result['requests'] == [] and write_requests(controller) == []
    assert confirmer.shown == [], 'nothing to confirm'
    assert store.load(plan_id).status is PlanStatus.APPLIED
    assert 'rollback_plan_id' not in result


async def test_put_body_is_identity_version_and_the_full_array_only(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    """Council (Grok Q1.4): a partial rest/device document is how one plan wipes a device."""
    site.device['name'] = 'Desk Switch 5-port'
    site.device['mgmt_network_id'] = 'net-mgmt'
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    await apply_port_plan(
        plan_id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=tmp_path / 'w.jsonl',
    )
    body = site.puts[0]
    assert set(body) == {'_id', 'mac', 'port_overrides', 'cfgversion'}
    assert body['cfgversion'] == 'abc123'
    untouched = {o['port_idx']: o for o in body['port_overrides'] if o['port_idx'] != 4}
    baseline = {
        o['port_idx']: o for o in store.load(plan_id).before_overrides if o['port_idx'] != 4
    }
    assert untouched == baseline


def test_fingerprint_flips_on_a_non_target_field_change() -> None:
    """Council (Grok Q1.5): every field of every entry is hashed, not just portconf_id."""
    import copy
    from tests.ports.conftest import OVERRIDES
    from unifi_mapper.ports.overrides import fingerprint

    changed = copy.deepcopy(OVERRIDES)
    changed[0]['poe_mode'] = 'off'
    assert fingerprint(OVERRIDES) != fingerprint(changed)


# --- Q1.4: two applies of one plan at once ------------------------------------------------


class BarrierConfirmer:
    """Holds every caller at the prompt until ``arrivals`` of them are waiting, then answers."""

    def __init__(self, arrivals: int, decision: Decision = Decision.ACCEPTED) -> None:
        self.decision = decision
        self._event = asyncio.Event()
        self._arrivals = arrivals
        self.waiting = 0
        self.asked = 0

    async def __call__(self, plan: Any, summary: dict[str, Any]) -> Decision:
        self.asked += 1
        self.waiting += 1
        if self.waiting >= self._arrivals:
            self._event.set()
        await self._event.wait()
        return self.decision

    def release(self) -> None:
        self._event.set()


async def _apply_outcome(**kw: Any) -> dict[str, Any] | ToolError:
    try:
        return await apply_port_plan(**kw)
    except ToolError as exc:
        return exc


async def test_concurrent_applies_of_one_plan_write_once_and_ask_once(
    controller: FakeController, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    confirmer = BarrierConfirmer(arrivals=1)
    # Only the first caller ever reaches the prompt; the barrier is opened by the test so the
    # second caller has provably been refused while the first is still waiting on the human.
    confirmer._event.clear()
    confirmer._arrivals = 99
    kw = {'store': store, 'client_factory': writer(controller), 'audit_path': tmp_path / 'w'}
    first = asyncio.create_task(_apply_outcome(plan_id=plan_id, confirmer=confirmer, **kw))
    for _ in range(50):
        await asyncio.sleep(0)
        if confirmer.waiting:
            break
    assert confirmer.waiting == 1, 'the first apply must be at the prompt'
    assert store.load(plan_id).status is PlanStatus.APPLYING

    second = await _apply_outcome(plan_id=plan_id, confirmer=confirmer, **kw)
    assert isinstance(second, ToolError) and second.error_code == PLAN_ALREADY_USED
    assert 'applying' in second.message
    assert confirmer.asked == 1

    confirmer.release()
    result = await first
    assert isinstance(result, dict) and result['applied'] is True
    assert len(write_requests(controller)) == 1
    assert store.load(plan_id).status is PlanStatus.APPLIED
    assert not (store.directory / f'{plan_id}.applying').exists()


async def test_two_applies_racing_the_claim_write_exactly_once(
    controller: FakeController, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    confirmer = BarrierConfirmer(arrivals=1)
    kw = {'store': store, 'client_factory': writer(controller), 'audit_path': tmp_path / 'w'}
    outcomes = await asyncio.gather(
        _apply_outcome(plan_id=plan_id, confirmer=confirmer, **kw),
        _apply_outcome(plan_id=plan_id, confirmer=confirmer, **kw),
    )
    applied = [o for o in outcomes if isinstance(o, dict)]
    refused = [o for o in outcomes if isinstance(o, ToolError)]
    assert len(applied) == 1 and len(refused) == 1
    assert refused[0].error_code == PLAN_ALREADY_USED
    assert confirmer.asked == 1
    assert len(write_requests(controller)) == 1


@pytest.mark.parametrize(
    ('decision', 'code'),
    [(Decision.DECLINED, APPLY_DECLINED), (Decision.UNAVAILABLE, ELICITATION_UNAVAILABLE)],
)
async def test_a_refused_claim_releases_the_plan_for_the_cli(
    controller: FakeController, store: PortPlanStore, tmp_path: Path, decision: Decision, code: str
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    kw = {'store': store, 'client_factory': writer(controller), 'audit_path': tmp_path / 'w'}
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(plan_id, Confirmer(decision), **kw)
    assert exc.value.error_code == code
    assert store.load(plan_id).status is PlanStatus.PLANNED
    assert not (store.directory / f'{plan_id}.applying').exists()
    # The suggestion promised the CLI could apply it: it can.
    result = await apply_port_plan(plan_id, Confirmer(Decision.ACCEPTED), **kw)
    assert result['applied'] is True


async def test_a_held_refusal_releases_the_claim(
    controller: FakeController, store: PortPlanStore, tmp_path: Path, held_port_5: HeldPorts
) -> None:
    plan_id = await make_plan(controller, store, port=5, profile_id=ACCESS_HOME, held=held_port_5)
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w',
        )
    assert exc.value.error_code == HELD_CONFIG_BLOCKED
    assert store.load(plan_id).status is PlanStatus.PLANNED
    assert not (store.directory / f'{plan_id}.applying').exists()


async def test_a_stale_or_failed_apply_keeps_its_final_status_and_drops_the_lock(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    site.put_response = httpx.Response(200, json=legacy([site.device]))
    kw = {'store': store, 'client_factory': writer(controller), 'audit_path': tmp_path / 'w'}
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(plan_id, Confirmer(Decision.ACCEPTED), **kw)
    assert exc.value.error_code == VERIFY_FAILED
    assert store.load(plan_id).status is PlanStatus.FAILED
    assert not (store.directory / f'{plan_id}.applying').exists()
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(plan_id, Confirmer(Decision.ACCEPTED), **kw)
    assert exc.value.error_code == PLAN_ALREADY_USED


def test_claim_is_atomic_and_release_restores_planned(store: PortPlanStore) -> None:
    from tests.mcp.test_port_writes import _plan

    plan = _plan()
    store.save(plan)
    claimed = store.claim(plan)
    assert claimed.status is PlanStatus.APPLYING
    assert store.load(plan.id).status is PlanStatus.APPLYING
    assert (store.directory / f'{plan.id}.applying').is_file()
    with pytest.raises(FileExistsError):
        store.claim(store.load(plan.id))
    released = store.release(claimed)
    assert released.status is PlanStatus.PLANNED
    assert store.load(plan.id).status is PlanStatus.PLANNED
    assert not (store.directory / f'{plan.id}.applying').exists()
    store.release(released)  # idempotent: no lock, no error


def test_an_orphaned_lock_from_a_crashed_apply_is_reported_as_applying(
    store: PortPlanStore,
) -> None:
    from tests.mcp.test_port_writes import _plan

    plan = _plan()
    store.save(plan)
    store.claim(plan)
    # The process died between claim and outcome: the plan reads as applying and a second
    # apply is refused with the lock path in the suggestion, so the operator can judge it.
    assert store.load(plan.id).status is PlanStatus.APPLYING
    with pytest.raises(FileExistsError):
        store.claim(store.load(plan.id))


# --- Q1.7: the PUT landed but its response was lost ----------------------------------------


def _put_applies_then_times_out(site: Site) -> None:
    """Make the fake apply the PUT and then raise ``httpx.ReadTimeout`` instead of answering."""
    real = site._device_put

    def put(request: httpx.Request) -> Any:
        if request.method == 'PUT':
            real(request)  # the controller took the write
            raise httpx.ReadTimeout('the response never arrived', request=request)
        return real(request)

    site._device_put = put  # type: ignore[method-assign]


async def test_a_lost_put_response_whose_write_landed_is_a_success(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    _put_applies_then_times_out(site)
    controller.routes.update(site.routes())
    audit = tmp_path / 'w.jsonl'
    result = await apply_port_plan(
        plan_id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=audit,
    )
    assert result['applied'] is True
    assert result['put_response_lost'] is True
    assert result['requests'] == [['PUT', DEVICE_PATH]]
    assert result['rollback_plan_id']
    assert store.load(plan_id).status is PlanStatus.APPLIED
    line = json.loads(audit.read_text().splitlines()[-1])
    assert line['outcome'] == 'applied' and line['put_response_lost'] is True
    assert line['rollback_plan_id'] == result['rollback_plan_id']
    assert len(write_requests(controller)) == 1


async def test_a_lost_put_response_whose_write_did_not_land_is_still_failed(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)

    def put(request: httpx.Request) -> Any:
        if request.method == 'PUT':
            raise httpx.ReadTimeout('gone', request=request)  # nothing was applied
        return legacy([site.device])

    controller.routes[f'{API}/rest/device/{SWITCH_ID}'] = put
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    assert exc.value.error_code == 'CONTROLLER_UNREACHABLE'
    assert store.load(plan_id).status is PlanStatus.FAILED
    line = json.loads(audit.read_text().splitlines()[-1])
    assert line['outcome'] == 'error' and line['rollback_plan_id']
    assert line.get('put_response_lost') is None


# --- S7 (pre-live review 2026-11-16): no failure leaves a plan locked in `applying` ----------


class Interrupt(BaseException):
    """A BaseException that is not KeyboardInterrupt (which pytest would act on itself)."""


class RaisingConfirmer:
    async def __call__(self, plan: Any, summary: dict[str, Any]) -> Decision:
        raise RuntimeError('the prompt blew up')


def _moved_on(site: Site) -> None:
    site.device['port_overrides'] = merge_port_override(
        site.device['port_overrides'], 5, {'portconf_id': ACCESS_HOME}
    )


def _factory_raises(controller: FakeController) -> Any:
    def factory() -> UniFiClient:
        raise ToolError('no credentials', 'CREDENTIALS_MISSING')

    return factory


Knob = tuple[str, Callable[[Site], None], str, Any, set[PlanStatus]]

# name, how the Site fails, how the plan is made, the exception apply raises, the statuses
# the plan may end in. `None` for the exception means "any BaseException".
FAILURE_KNOBS: list[Knob] = [
    (
        'post-500',
        lambda s: setattr(
            s,
            'post_response',
            httpx.Response(500, json={'meta': {'rc': 'error', 'msg': 'api.err'}}),
        ),
        'create',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'post-no-id',
        lambda s: setattr(s, 'post_response', httpx.Response(200, json=legacy([{'name': 'x'}]))),
        'create',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'post-empty',
        lambda s: setattr(s, 'post_response', httpx.Response(200, json=legacy([]))),
        'create',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'post-timeout',
        lambda s: setattr(s, 'post_raises', httpx.ReadTimeout('gone')),
        'create',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'put-400',
        lambda s: setattr(
            s,
            'put_response',
            httpx.Response(400, json={'meta': {'rc': 'error', 'msg': 'api.err.Invalid'}}),
        ),
        'existing',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'put-no-change',
        lambda s: setattr(s, 'put_response', httpx.Response(200, json=legacy([s.device]))),
        'existing',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'put-timeout-not-landed',
        lambda s: setattr(s, 'put_raises', httpx.ReadTimeout('gone')),
        'existing',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'put-interrupted',
        lambda s: setattr(s, 'put_raises', Interrupt()),
        'existing',
        Interrupt,
        {PlanStatus.FAILED},
    ),
    (
        'reread-unreachable-after-put',
        lambda s: setattr(s, 'stat_device_after_put', httpx.ReadTimeout('gone')),
        'existing',
        ToolError,
        {PlanStatus.FAILED},
    ),
    (
        'reread-500-after-put',
        lambda s: setattr(
            s, 'stat_device_after_put', httpx.Response(500, json={'meta': {'rc': 'error'}})
        ),
        'existing',
        ToolError,
        {PlanStatus.FAILED},
    ),
    ('stale', _moved_on, 'existing', ToolError, {PlanStatus.SUPERSEDED}),
    ('confirmer-raises', lambda s: None, 'confirmer-raises', RuntimeError, {PlanStatus.PLANNED}),
    ('client-factory-raises', lambda s: None, 'factory-raises', ToolError, {PlanStatus.FAILED}),
]


@pytest.mark.parametrize('knob', FAILURE_KNOBS, ids=[k[0] for k in FAILURE_KNOBS])
async def test_every_failure_leaves_the_plan_settled_and_unlocked(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path, knob: Knob
) -> None:
    """A plan ends `applied`, `failed`, `superseded` or back at `planned`; never `applying`."""
    name, break_site, mode, raises, final = knob
    if mode == 'create':
        plan_id = await make_plan(
            controller, store, native_network='Home LAN', tagged_networks=['255']
        )
    else:
        plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    break_site(site)
    controller.routes.update(site.routes())
    confirmer: Any = (
        RaisingConfirmer() if mode == 'confirmer-raises' else Confirmer(Decision.ACCEPTED)
    )
    factory = _factory_raises(controller) if mode == 'factory-raises' else writer(controller)
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(raises):
        await apply_port_plan(
            plan_id, confirmer, store=store, client_factory=factory, audit_path=audit
        )
    plan = store.load(plan_id)
    assert plan.status in final, name
    assert plan.status is not PlanStatus.APPLYING
    assert not store.lock_path(plan_id).exists(), f'{name}: lock left behind'
    locks = list(store.directory.glob('*.applying'))
    assert locks == [], f'{name}: {locks}'
    if plan.status is PlanStatus.PLANNED:
        assert not audit.exists(), 'a released plan was never an attempt'
        # the CLI command the refusal names still works
        assert (
            await apply_port_plan(
                plan_id,
                Confirmer(Decision.ACCEPTED),
                store=store,
                client_factory=writer(controller),
                audit_path=audit,
            )
        )['applied'] is True
    else:
        line = json.loads(audit.read_text().splitlines()[-1])
        assert line['plan_id'] == plan_id and line['outcome'] in (
            'error',
            'stale',
            'verify_failed',
        )


async def test_a_profile_post_without_an_id_is_failed_audited_and_names_the_orphan(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    from unifi_mapper.ports.apply import PROFILE_CREATE_UNVERIFIED

    plan_id = await make_plan(
        controller, store, native_network='Home LAN', tagged_networks=['255']
    )
    site.post_response = httpx.Response(200, json=legacy([{'name': 'trunk-home-lan-n1-t255'}]))
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    assert exc.value.error_code == PROFILE_CREATE_UNVERIFIED
    assert exc.value.error_code != VERIFY_FAILED
    assert 'trunk-home-lan-n1-t255' in exc.value.message
    assert store.load(plan_id).status is PlanStatus.FAILED
    assert not store.lock_path(plan_id).exists()
    line = json.loads(audit.read_text().splitlines()[-1])
    assert line['outcome'] == 'error' and line['error'] == PROFILE_CREATE_UNVERIFIED
    assert line['requests'] == [['POST', f'{API}/rest/portconf']]
    assert len(site.puts) == 0, 'the port was never assigned a profile the apply cannot name'


async def test_an_error_on_the_reread_after_a_landed_put_says_the_controller_was_written(
    controller: FakeController, site: Site, store: PortPlanStore, tmp_path: Path
) -> None:
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    site.stat_device_after_put = httpx.ReadTimeout('gone')
    controller.routes.update(site.routes())
    audit = tmp_path / 'w.jsonl'
    with pytest.raises(ToolError) as exc:
        await apply_port_plan(
            plan_id,
            Confirmer(Decision.ACCEPTED),
            store=store,
            client_factory=writer(controller),
            audit_path=audit,
        )
    assert site.device['port_overrides'][1]['portconf_id'] == TRUNK_ALL  # it landed
    line = json.loads(audit.read_text().splitlines()[-1])
    assert line['outcome'] == 'error' and line['rollback_plan_id']
    assert line['requests'] == [['PUT', DEVICE_PATH]]
    assert exc.value.error_code == 'CONTROLLER_UNREACHABLE'
    assert store.load(plan_id).status is PlanStatus.FAILED


# --- B2 (pre-live review 2026-11-16): the client goes away while the human is being asked ---


class HangingConfirmer:
    """Waits at the prompt until released; the human never answers in these tests."""

    def __init__(self) -> None:
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, plan: Any, summary: dict[str, Any]) -> Decision:
        self.waiting.set()
        await self.release.wait()
        return Decision.ACCEPTED


async def test_cancelling_the_apply_at_the_prompt_releases_the_claim(
    controller: FakeController, store: PortPlanStore, tmp_path: Path
) -> None:
    """An MCP client disconnect cancels the tool task (anyio); the plan must come back."""
    plan_id = await make_plan(controller, store, profile_id=TRUNK_ALL)
    confirmer = HangingConfirmer()
    audit = tmp_path / 'w.jsonl'
    task = asyncio.create_task(
        apply_port_plan(
            plan_id, confirmer, store=store, client_factory=writer(controller), audit_path=audit
        )
    )
    await asyncio.wait_for(confirmer.waiting.wait(), 5)
    assert store.load(plan_id).status is PlanStatus.APPLYING
    assert store.lock_path(plan_id).exists()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert store.load(plan_id).status is PlanStatus.PLANNED
    assert not store.lock_path(plan_id).exists()
    assert write_requests(controller) == []
    assert not audit.exists(), 'nothing was attempted, so nothing is audited'
    # The plan is still good: the CLI command the operator falls back to works.
    result = await apply_port_plan(
        plan_id,
        Confirmer(Decision.ACCEPTED),
        store=store,
        client_factory=writer(controller),
        audit_path=audit,
    )
    assert result['applied'] is True
