"""``plan_port_change`` and ``list_port_profiles``: reads only, a plan file as output."""

from __future__ import annotations

import pytest
from tests.fake_controller import FakeController, serving
from tests.ports.conftest import ACCESS_HOME, CCTV, HOME, MGMT, SWITCH_MAC, TRUNK_ALL, Site
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.ports.held import HeldPorts
from unifi_mapper.ports.plan import PlanStatus, PortPlanStore
from unifi_mapper.ports.planner import plan_port_change
from unifi_mapper.ports.profiles import NEW_PROFILE_PLACEHOLDER, list_port_profiles


async def test_list_port_profiles_summarises_vlans_and_usage(controller: FakeController) -> None:
    async with serving(controller):
        profiles = await list_port_profiles()
    by_name = {p['name']: p for p in profiles}
    trunk = by_name['Trunk VLAN 1 Home 2.5 Gbps']
    assert trunk['id'] == TRUNK_ALL
    assert trunk['native'] == {'name': 'Home LAN', 'vlan': 1}
    assert trunk['tagged'] == 'all'
    assert trunk['is_trunk'] is True
    assert trunk['speed'] == 2500
    assert trunk['ports_using'] == 2
    access = by_name['Access Port VLAN 1 Home Auto']
    assert access['tagged'] == []
    assert access['is_trunk'] is False
    assert access['ports_using'] == 1
    assert access['standard_name'] == 'trunk-home-lan-n1'
    assert controller.methods == {'GET'}


async def test_plan_by_existing_profile_id(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            'desk switch', 4, profile_id=TRUNK_ALL, store=store, held=no_held
        )
    plan = store.load(result['plan_id'])
    assert plan.status is PlanStatus.PLANNED
    assert plan.switch_mac == SWITCH_MAC and plan.port_idx == 4
    assert plan.profile.existing_id == TRUNK_ALL and not plan.profile.creates
    assert plan.before_overrides == Site().device['port_overrides']
    assert [d['port_idx'] for d in plan.diff()] == [4]
    assert plan.diff()[0]['after'] == {'portconf_id': TRUNK_ALL}
    assert result['diff'] == plan.diff()
    assert result['held'] is False
    assert result['creates_profile'] is False
    assert result['cli_apply'] == f'unifi-mapper ports apply --plan {plan.id}'
    assert result['rollback_profile_id'] == ACCESS_HOME
    assert controller.methods == {'GET'}


async def test_plan_by_vlans_reuses_a_profile_with_the_standard_name(
    controller: FakeController, site: Site, store: PortPlanStore, no_held: HeldPorts
) -> None:
    site.profiles.append(
        {
            '_id': 'prof-std',
            'name': 'trunk-home-lan-n1-t10-255',
            'forward': 'customize',
            'native_networkconf_id': HOME,
            'tagged_networkconf_ids': [CCTV, MGMT],
            'tagged_vlan_mgmt': 'custom',
        }
    )
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            4,
            native_network='Home LAN',
            tagged_networks=['255', 'cctv'],
            store=store,
            held=no_held,
        )
    plan = store.load(result['plan_id'])
    assert plan.profile.existing_id == 'prof-std'
    assert plan.profile_name == 'trunk-home-lan-n1-t10-255'
    assert result['creates_profile'] is False


async def test_plan_by_vlans_creates_a_profile_payload_when_none_matches(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            '192.0.2.182',
            4,
            native_network='home-lan',
            tagged_networks=['management', '10'],
            store=store,
            held=no_held,
        )
    plan = store.load(result['plan_id'])
    assert plan.profile.creates
    create = plan.profile.create
    assert create is not None
    assert create['name'] == 'trunk-home-lan-n1-t10-255'
    assert create['forward'] == 'customize'
    assert create['native_networkconf_id'] == HOME
    assert sorted(create['tagged_networkconf_ids']) == sorted([CCTV, MGMT])
    assert create['tagged_vlan_mgmt'] == 'custom'
    assert '_id' not in create and 'site_id' not in create
    target = next(e for e in plan.after_overrides if e['port_idx'] == 4)
    assert target['portconf_id'] == NEW_PROFILE_PLACEHOLDER
    assert result['creates_profile'] is True
    assert result['profile_name'] == 'trunk-home-lan-n1-t10-255'


async def test_plan_marks_a_held_port(
    controller: FakeController, store: PortPlanStore, held_port_5: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC, 5, profile_id=ACCESS_HOME, store=store, held=held_port_5
        )
    plan = store.load(result['plan_id'])
    assert plan.held is True and plan.allow_held is False
    assert result['held'] is True
    assert any('held' in n for n in plan.notes)
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC, 5, profile_id=ACCESS_HOME, store=store, held=held_port_5, allow_held=True
        )
    assert store.load(result['plan_id']).allow_held is True


async def test_plan_rejects_unknown_switch_port_profile_and_network(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        with pytest.raises(ToolError) as exc:
            await plan_port_change('nope', 1, profile_id=TRUNK_ALL, store=store, held=no_held)
        assert exc.value.error_code == 'DEVICE_NOT_FOUND'
        with pytest.raises(ToolError) as exc:
            await plan_port_change(SWITCH_MAC, 9, profile_id=TRUNK_ALL, store=store, held=no_held)
        assert exc.value.error_code == 'PORT_NOT_FOUND'
        with pytest.raises(ToolError) as exc:
            await plan_port_change(SWITCH_MAC, 1, profile_id='prof-x', store=store, held=no_held)
        assert exc.value.error_code == 'PROFILE_NOT_FOUND'
        with pytest.raises(ToolError) as exc:
            await plan_port_change(
                SWITCH_MAC,
                1,
                native_network='Home LAN',
                tagged_networks=['999'],
                store=store,
                held=no_held,
            )
        assert exc.value.error_code == 'NETWORK_NOT_FOUND'
        with pytest.raises(ToolError) as exc:
            await plan_port_change(SWITCH_MAC, 1, store=store, held=no_held)
        assert exc.value.error_code == 'INVALID_PARAMETERS'
        with pytest.raises(ToolError) as exc:
            await plan_port_change(
                SWITCH_MAC,
                1,
                native_network='Management',
                tagged_networks=['255'],
                store=store,
                held=no_held,
            )
        assert exc.value.error_code == 'INVALID_PARAMETERS'
    assert controller.methods == {'GET'}


async def test_plan_is_a_noop_when_the_port_already_has_the_profile(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC, 1, profile_id=TRUNK_ALL, store=store, held=no_held
        )
    assert result['noop'] is True
    assert result['diff'] == []


# --- S1 (pre-live review 2026-11-16): a created trunk keeps the port's link settings --------


async def test_a_trunk_created_for_a_speed_pinned_port_keeps_the_pin_and_names_it(
    controller: FakeController, site: Site, store: PortPlanStore, no_held: HeldPorts
) -> None:
    """Port 1 is on 'Trunk VLAN 1 Home 2.5 Gbps' (speed 2500, autoneg false)."""
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            1,
            native_network='Home LAN',
            tagged_networks=['255', '10'],
            store=store,
            held=no_held,
        )
    plan = store.load(result['plan_id'])
    assert plan.profile.creates
    create = plan.profile.create
    assert create is not None
    assert create['name'] == 'trunk-home-lan-n1-t10-255-2500'
    assert create['speed'] == 2500 and create['autoneg'] is False
    assert create['poe_mode'] == 'auto'
    assert result['profile_name'] == 'trunk-home-lan-n1-t10-255-2500'
    assert any('keeps 2.5 Gbps pinned' in note for note in result['notes'])
    assert not any('autoneg' in note for note in result['notes'])


async def test_a_trunk_created_for_an_autoneg_port_uses_the_defaults_and_the_plain_name(
    controller: FakeController, site: Site, store: PortPlanStore, no_held: HeldPorts
) -> None:
    """Port 4 is on 'Access Port VLAN 1 Home Auto' (autoneg, no speed); its PoE mode is kept."""
    site.profiles[0]['poe_mode'] = 'off'
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            4,
            native_network='Home LAN',
            tagged_networks=['255', '10'],
            store=store,
            held=no_held,
        )
    create = store.load(result['plan_id']).profile.create
    assert create is not None
    assert create['name'] == 'trunk-home-lan-n1-t10-255'
    assert create['autoneg'] is True and 'speed' not in create
    assert create['poe_mode'] == 'off'
    assert any('autoneg' in note for note in result['notes'])
    assert not any('pinned' in note for note in result['notes'])


async def test_a_port_without_an_override_takes_its_link_settings_from_the_port_table(
    controller: FakeController, site: Site, store: PortPlanStore, no_held: HeldPorts
) -> None:
    """Port 2 has no override; the port_table names the profile it runs (the 2.5 Gbps trunk)."""
    site.device['port_table'][1]['portconf_id'] = TRUNK_ALL
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            2,
            native_network='Home LAN',
            tagged_networks=['10'],
            store=store,
            held=no_held,
        )
    create = store.load(result['plan_id']).profile.create
    assert create is not None
    assert create['name'] == 'trunk-home-lan-n1-t10-2500'
    assert create['speed'] == 2500 and create['autoneg'] is False


async def test_a_pinned_speed_trunk_with_the_suffixed_name_is_reused(
    controller: FakeController, site: Site, store: PortPlanStore, no_held: HeldPorts
) -> None:
    site.profiles.append(
        {
            '_id': 'prof-std-2500',
            'name': 'trunk-home-lan-n1-t10-255-2500',
            'forward': 'customize',
            'native_networkconf_id': HOME,
            'tagged_networkconf_ids': [CCTV, MGMT],
            'tagged_vlan_mgmt': 'custom',
            'speed': 2500,
            'autoneg': False,
        }
    )
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            1,
            native_network='Home LAN',
            tagged_networks=['255', '10'],
            store=store,
            held=no_held,
        )
    plan = store.load(result['plan_id'])
    assert plan.profile.existing_id == 'prof-std-2500' and not plan.profile.creates
    assert result['creates_profile'] is False
    assert any('keeps 2.5 Gbps pinned' in note for note in result['notes'])


async def test_list_port_profiles_standard_name_carries_a_pinned_speed(
    controller: FakeController, site: Site
) -> None:
    site.profiles.append(
        {
            '_id': 'prof-pinned',
            'name': 'Trunk Mgmt + CCTV 1 Gbps',
            'forward': 'customize',
            'native_networkconf_id': MGMT,
            'tagged_networkconf_ids': [CCTV],
            'tagged_vlan_mgmt': 'custom',
            'speed': 1000,
            'autoneg': False,
        }
    )
    async with serving(controller):
        profiles = await list_port_profiles()
    by_name = {p['name']: p for p in profiles}
    assert by_name['Trunk Mgmt + CCTV 1 Gbps']['standard_name'] == 'trunk-management-n255-t10-1000'


# --- S3 (pre-live review 2026-11-16): the plan carries what a human can judge --------------


async def test_a_plan_resolves_the_profile_ids_in_its_diff_to_names(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC,
            1,
            native_network='Home LAN',
            tagged_networks=['255', '10'],
            store=store,
            held=no_held,
        )
    plan = store.load(result['plan_id'])
    assert plan.profile_names == {
        TRUNK_ALL: 'Trunk VLAN 1 Home 2.5 Gbps',
        NEW_PROFILE_PLACEHOLDER: 'trunk-home-lan-n1-t10-255-2500',
    }
    assert plan.carries is not None
    assert plan.carries.model_dump() == {
        'native': {'name': 'Home LAN', 'vlan': 1},
        'tagged': [{'name': 'CCTV', 'vlan': 10}, {'name': 'Management', 'vlan': 255}],
        'link': 'keeps 2.5 Gbps pinned',
    }
    assert result['profile_names'] == plan.profile_names
    assert result['carries'] == (
        'native Home LAN (1); tagged CCTV (10), Management (255); keeps 2.5 Gbps pinned'
    )
    assert result['changes'] == [
        {
            'port_idx': 1,
            'before': "profile 'Trunk VLAN 1 Home 2.5 Gbps'",
            'after': '<new: trunk-home-lan-n1-t10-255-2500>',
        }
    ]


async def test_a_plan_for_an_existing_profile_describes_what_that_profile_carries(
    controller: FakeController, store: PortPlanStore, no_held: HeldPorts
) -> None:
    async with serving(controller):
        result = await plan_port_change(
            SWITCH_MAC, 4, profile_id=TRUNK_ALL, store=store, held=no_held
        )
    plan = store.load(result['plan_id'])
    assert plan.profile_names == {
        ACCESS_HOME: 'Access Port VLAN 1 Home Auto',
        TRUNK_ALL: 'Trunk VLAN 1 Home 2.5 Gbps',
    }
    assert result['carries'] == 'native Home LAN (1); tagged all networks; keeps 2.5 Gbps pinned'
    assert result['changes'] == [
        {
            'port_idx': 4,
            'before': "profile 'Access Port VLAN 1 Home Auto'",
            'after': "profile 'Trunk VLAN 1 Home 2.5 Gbps'",
        }
    ]
