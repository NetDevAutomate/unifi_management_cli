"""Pure pieces of the port-change path: naming standard, override merge, fingerprint,
held list, plan model. No controller, no I/O beyond tmp_path."""

from __future__ import annotations

import json
import pytest
from pathlib import Path
from unifi_mapper.ports.held import HeldPorts, parse_held_ports
from unifi_mapper.ports.naming import canonical_vlan_name, trunk_profile_name
from unifi_mapper.ports.overrides import fingerprint, merge_port_override, overrides_diff
from unifi_mapper.ports.plan import PlanStatus, PortChangePlan, PortPlanStore, ProfileSpec


# --- naming ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('Management', 'management'),
        ('Home LAN', 'home-lan'),
        ('CCTV', 'cctv'),
        ('IoT', 'iot'),
        ('BT ISP', 'bt-isp'),
        ('VLAN 20 - IoT', 'iot'),
    ],
)
def test_canonical_vlan_name(raw: str, expected: str) -> None:
    assert canonical_vlan_name(raw) == expected


def test_canonical_vlan_name_rejects_empty() -> None:
    with pytest.raises(ValueError):
        canonical_vlan_name('VLAN 10')


def test_trunk_profile_name_is_deterministic_and_kebab() -> None:
    name = trunk_profile_name(native=('Home LAN', 1), tagged=[('Management', 255), ('CCTV', 10)])
    assert name == 'trunk-home-lan-n1-t10-255'
    # order of tagged input does not matter
    assert (
        trunk_profile_name(native=('home-lan', 1), tagged=[('cctv', 10), ('management', 255)])
        == name
    )


def test_trunk_profile_name_without_tags_is_access_style() -> None:
    assert trunk_profile_name(native=('IoT', 20), tagged=[]) == 'trunk-iot-n20'


def test_trunk_profile_name_carries_a_pinned_speed_as_a_suffix() -> None:
    # A 2.5 Gbps-pinned trunk and an autoneg trunk with the same VLANs are different profiles
    # on the controller, so they need different standard names; the no-pin form is unchanged.
    pinned = trunk_profile_name(
        native=('Home LAN', 1), tagged=[('CCTV', 10), ('Management', 255)], speed=2500
    )
    assert pinned == 'trunk-home-lan-n1-t10-255-2500'
    assert trunk_profile_name(native=('IoT', 20), tagged=[], speed=1000) == 'trunk-iot-n20-1000'
    assert (
        trunk_profile_name(native=('Home LAN', 1), tagged=[('CCTV', 10)], speed=None)
        == 'trunk-home-lan-n1-t10'
    )


# --- override merge -------------------------------------------------------------------

OVERRIDES = [
    {'port_idx': 1, 'setting_preference': 'manual', 'name': 'Port 1', 'portconf_id': 'A'},
    {
        'port_idx': 5,
        'setting_preference': 'manual',
        'name': 'Held',
        'portconf_id': 'B',
        'speed': 10000,
    },
    {'port_idx': 8, 'name': 'Eight', 'portconf_id': 'A'},
]


def test_merge_changes_only_the_target_entry_and_keeps_others_field_identical() -> None:
    merged = merge_port_override(OVERRIDES, 8, {'portconf_id': 'NEW'})
    by_idx = {o['port_idx']: o for o in merged}
    assert by_idx[1] == OVERRIDES[0]
    assert by_idx[5] == OVERRIDES[1]
    assert by_idx[8] == {'port_idx': 8, 'name': 'Eight', 'portconf_id': 'NEW'}
    assert [o['port_idx'] for o in merged] == [1, 5, 8]
    # the input is not mutated
    assert OVERRIDES[2]['portconf_id'] == 'A'


def test_merge_adds_an_entry_for_a_port_without_one() -> None:
    merged = merge_port_override(OVERRIDES, 3, {'portconf_id': 'NEW'})
    assert {'port_idx': 3, 'portconf_id': 'NEW', 'setting_preference': 'manual'} in merged
    assert len(merged) == 4


def test_merge_drops_an_invalid_speed_only_on_the_target() -> None:
    merged = merge_port_override(
        [{'port_idx': 2, 'speed': 1234}, {'port_idx': 3, 'speed': 999}], 2, {'portconf_id': 'X'}
    )
    assert merged[0] == {'port_idx': 2, 'portconf_id': 'X'}
    assert merged[1] == {'port_idx': 3, 'speed': 999}


def test_fingerprint_is_order_and_whitespace_independent() -> None:
    a = fingerprint(OVERRIDES)
    b = fingerprint(list(reversed(OVERRIDES)))
    assert a == b and len(a) == 64
    assert fingerprint(merge_port_override(OVERRIDES, 8, {'portconf_id': 'NEW'})) != a


def test_overrides_diff_reports_changed_ports_only() -> None:
    after = merge_port_override(OVERRIDES, 8, {'portconf_id': 'NEW'})
    diff = overrides_diff(OVERRIDES, after)
    assert diff == [
        {'port_idx': 8, 'before': {'portconf_id': 'A'}, 'after': {'portconf_id': 'NEW'}}
    ]


# --- held ports -----------------------------------------------------------------------


def test_parse_held_ports_accepts_mac_and_name_keys() -> None:
    held = parse_held_ports('aa:bb:cc:dd:ee:ff:5, USW Flex XG:5 ,aabbccddeeff:7')
    assert held.is_held(mac='AA:BB:CC:DD:EE:FF', name='anything', port=5)
    assert held.is_held(mac='00:00:00:00:00:00', name='USW Flex XG', port=5)
    assert held.is_held(mac='aa-bb-cc-dd-ee-ff', name='x', port=7)
    assert not held.is_held(mac='aa:bb:cc:dd:ee:ff', name='USW Flex XG', port=6)
    assert len(held.entries) == 3


def test_parse_held_ports_empty_and_malformed() -> None:
    assert parse_held_ports(None).entries == ()
    assert parse_held_ports('').entries == ()
    with pytest.raises(ValueError, match='port'):
        parse_held_ports('switch:notaport')
    with pytest.raises(ValueError, match='switch:port'):
        parse_held_ports('justaswitch')


def test_held_ports_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('UNIFI_HELD_PORTS', 'sw:1')
    assert HeldPorts.from_env().is_held(mac='', name='sw', port=1)
    monkeypatch.delenv('UNIFI_HELD_PORTS')
    assert HeldPorts.from_env().entries == ()


# --- plan model and store -------------------------------------------------------------


def make_plan(**overrides: object) -> PortChangePlan:
    before = OVERRIDES
    after = merge_port_override(before, 8, {'portconf_id': 'NEW'})
    data: dict[str, object] = {
        'switch_mac': '02:00:00:00:00:0a',
        'switch_id': 'dev-1',
        'switch_name': 'Office Desk',
        'port_idx': 8,
        'before_overrides': before,
        'after_overrides': after,
        'baseline_fingerprint': fingerprint(before),
        'profile': ProfileSpec(existing_id='NEW'),
        'held': False,
        'allow_held': False,
    }
    data.update(overrides)
    return PortChangePlan(**data)  # type: ignore[arg-type]


def test_plan_has_id_rollback_and_cli_command() -> None:
    plan = make_plan()
    assert plan.status is PlanStatus.PLANNED
    assert plan.id.startswith('port-')
    rollback = plan.rollback_plan()
    assert rollback.before_overrides == plan.after_overrides
    assert rollback.after_overrides == plan.before_overrides
    assert rollback.profile.existing_id == 'A'
    assert rollback.rollback_of == plan.id
    assert plan.cli_apply_command().startswith('unifi-mapper ports apply --plan ')
    assert plan.diff() == [
        {'port_idx': 8, 'before': {'portconf_id': 'A'}, 'after': {'portconf_id': 'NEW'}}
    ]


def test_plan_with_profile_to_create_names_it_in_the_standard() -> None:
    plan = make_plan(
        profile=ProfileSpec(
            create={'name': 'trunk-home-lan-n1-t10-255', 'forward': 'customize'},
        )
    )
    assert plan.profile.creates
    assert (
        plan.profile.create is not None
        and plan.profile.create['name'] == 'trunk-home-lan-n1-t10-255'
    )


def test_profile_spec_requires_exactly_one_of_existing_or_create() -> None:
    with pytest.raises(ValueError):
        ProfileSpec()
    with pytest.raises(ValueError):
        ProfileSpec(existing_id='x', create={'name': 'y'})


def test_plan_store_round_trip_and_mark_used(tmp_path: Path) -> None:
    store = PortPlanStore(tmp_path)
    plan = make_plan()
    path = store.save(plan)
    assert path == tmp_path / f'{plan.id}.json'
    assert json.loads(path.read_text())['port_idx'] == 8
    loaded = store.load(plan.id)
    assert loaded == plan
    store.mark(plan, PlanStatus.APPLIED)
    assert store.load(plan.id).status is PlanStatus.APPLIED
    assert [p.id for p in store.list()] == [plan.id]
    with pytest.raises(FileNotFoundError):
        store.load('port-missing')


def test_plan_store_rejects_ids_that_escape_the_directory(tmp_path: Path) -> None:
    store = PortPlanStore(tmp_path)
    with pytest.raises(ValueError, match='plan id'):
        store.load('../etc/passwd')


# --- resolve_network --------------------------------------------------------------------


def _networks_with_vpn_and_wan() -> list[dict]:
    """A real controller's networkconf: VPN servers and WANs have no VLAN and read as 1."""
    from tests.ports.conftest import NETWORKS

    return [
        *NETWORKS,
        {'_id': 'net-wg1', 'name': 'WireGuard Server 1', 'purpose': 'remote-user-vpn'},
        {'_id': 'net-wg2', 'name': 'WireGuard Server 2', 'purpose': 'remote-user-vpn'},
        {'_id': 'net-wan', 'name': 'Zen', 'purpose': 'wan'},
        {
            '_id': 'net-isp',
            'name': 'BT ISP',
            'purpose': 'vlan-only',
            'vlan_enabled': True,
            'vlan': 101,
        },
    ]


def test_resolve_network_by_vid_1_ignores_vpn_and_wan_networks() -> None:
    """Found live: five remote-user-vpn networks also read as VLAN 1, so '1' was ambiguous."""
    from unifi_mapper.ports.planner import resolve_network

    assert resolve_network(_networks_with_vpn_and_wan(), '1')['name'] == 'Home LAN'


def test_resolve_network_by_vid_matches_vlan_only_networks() -> None:
    from unifi_mapper.ports.planner import resolve_network

    assert resolve_network(_networks_with_vpn_and_wan(), '101')['name'] == 'BT ISP'


def test_resolve_network_by_vid_is_still_ambiguous_between_two_switched_networks() -> None:
    from unifi_mapper.core.utils.errors import ToolError
    from unifi_mapper.ports.planner import resolve_network

    nets = _networks_with_vpn_and_wan()
    nets.append(
        {
            '_id': 'net-dup',
            'name': 'Other 255',
            'purpose': 'corporate',
            'vlan_enabled': True,
            'vlan': 255,
        }
    )
    with pytest.raises(ToolError, match='255'):
        resolve_network(nets, '255')


# --- the state-path settings (issue 109: the contract suite points both at a tmp dir) -------


def test_plan_dir_and_audit_path_follow_their_env_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unifi_mapper.ports import apply as apply_mod
    from unifi_mapper.ports import plan as plan_mod

    monkeypatch.delenv(plan_mod.PLAN_DIR_ENV, raising=False)
    monkeypatch.delenv(apply_mod.AUDIT_PATH_ENV, raising=False)
    assert PortPlanStore().directory == plan_mod.DEFAULT_PLAN_DIR
    assert apply_mod.default_audit_path() == apply_mod.DEFAULT_AUDIT_PATH

    monkeypatch.setenv(plan_mod.PLAN_DIR_ENV, str(tmp_path / 'plans'))
    monkeypatch.setenv(apply_mod.AUDIT_PATH_ENV, '~/writes.jsonl')
    monkeypatch.setenv('HOME', str(tmp_path))
    assert PortPlanStore().directory == tmp_path / 'plans'  # read at build time, not import
    assert PortPlanStore(tmp_path / 'explicit').directory == tmp_path / 'explicit'
    assert apply_mod.default_audit_path() == tmp_path / 'writes.jsonl'  # ~ expanded

    monkeypatch.setenv(plan_mod.PLAN_DIR_ENV, '   ')
    assert PortPlanStore().directory == plan_mod.DEFAULT_PLAN_DIR  # blank means unset


# --- S3 (pre-live review 2026-11-16): the diff a human reads names profiles, not ids -------


NAMES = {
    '65b000000000000000000004': 'Trunk VLAN 1 Home 2.5 Gbps',
    '__new_profile__': 'trunk-home-lan-n1-t10-20-255-2500',
}


def test_describe_override_names_profiles_and_marks_a_new_one() -> None:
    from unifi_mapper.ports.plan import describe_override

    assert (
        describe_override({'portconf_id': '65b000000000000000000004'}, NAMES)
        == "profile 'Trunk VLAN 1 Home 2.5 Gbps'"
    )
    assert (
        describe_override({'portconf_id': '__new_profile__'}, NAMES)
        == '<new: trunk-home-lan-n1-t10-20-255-2500>'
    )
    # an id the plan did not resolve is still shown, labelled, never silently dropped
    assert describe_override({'portconf_id': 'prof-x'}, NAMES) == 'profile prof-x'
    # other override keys ride along; an empty side is the port-table default
    assert (
        describe_override({'portconf_id': 'prof-x', 'speed': 10000, 'name': 'Up'}, {})
        == 'name="Up", profile prof-x, speed=10000'
    )
    assert describe_override({}, NAMES) == '(no override: the port table default)'


def test_describe_diff_renders_every_changed_port() -> None:
    from unifi_mapper.ports.plan import describe_diff

    diff = [
        {
            'port_idx': 1,
            'before': {'portconf_id': '65b000000000000000000004'},
            'after': {'portconf_id': '__new_profile__'},
        }
    ]
    assert describe_diff(diff, NAMES) == [
        {
            'port_idx': 1,
            'before': "profile 'Trunk VLAN 1 Home 2.5 Gbps'",
            'after': '<new: trunk-home-lan-n1-t10-20-255-2500>',
        }
    ]


def test_trunk_content_describes_itself_for_the_human() -> None:
    from unifi_mapper.ports.plan import NetworkRef, TrunkContent

    content = TrunkContent(
        native=NetworkRef(name='Home LAN', vlan=1),
        tagged=[NetworkRef(name='CCTV', vlan=10), NetworkRef(name='Management', vlan=255)],
        link='keeps 2.5 Gbps pinned',
    )
    assert (
        content.describe()
        == 'native Home LAN (1); tagged CCTV (10), Management (255); keeps 2.5 Gbps pinned'
    )
    assert (
        TrunkContent(native=NetworkRef(name='IoT', vlan=20), tagged=[], link='autoneg').describe()
        == 'native IoT (20); no tagged networks; autoneg'
    )
    assert (
        TrunkContent(native=NetworkRef(name='Home LAN', vlan=1), tagged='all').describe()
        == 'native Home LAN (1); tagged all networks; autoneg'
    )


def test_a_rollback_plan_keeps_the_profile_names_and_names_the_previous_profile() -> None:
    before = [{'port_idx': 4, 'setting_preference': 'manual', 'portconf_id': 'prof-a'}]
    after = merge_port_override(before, 4, {'portconf_id': 'prof-b'})
    plan = PortChangePlan(
        switch_mac='02:00:00:00:00:0a',
        switch_id='dev',
        switch_name='Desk',
        port_idx=4,
        before_overrides=before,
        after_overrides=after,
        baseline_fingerprint=fingerprint(before),
        profile=ProfileSpec(existing_id='prof-b'),
        profile_name='B',
        profile_names={'prof-a': 'A', 'prof-b': 'B'},
    )
    rollback = plan.rollback_plan()
    assert rollback.profile_names == {'prof-a': 'A', 'prof-b': 'B'}
    assert rollback.profile_name == 'A'
    assert rollback.describe_diff() == [
        {'port_idx': 4, 'before': "profile 'B'", 'after': "profile 'A'"}
    ]
