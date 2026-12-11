"""build_inventory: every object that names the default network, with a stable key."""

from __future__ import annotations

import copy
from tests.migrate.conftest import (
    ACCESS_HOME_AUTO,
    ALL_PROFILE,
    IOT,
    MGMT,
    SRC,
    SWITCH_1,
    SWITCH_2,
    site,
)
from unifi_mapper.migrate.inventory import build_inventory, references


def test_the_recorded_site_counts() -> None:
    counts = build_inventory(site()).counts()
    assert counts == {
        'profiles': 10,
        'profiles_in_use': 2,
        'built_in_profiles': 3,
        'overrides': 1,
        'unprofiled_ports': 2,
        'wlans': 1,
        'settings': 3,
        'fixed_ips': 3,
        'fixed_ips_by_id': 3,
        'client_overrides': 0,
        'firewall_policies': 1,
        'managed_devices': 0,
        'clients': 2,
    }


def test_profiles_are_tagged_by_how_they_name_the_source() -> None:
    inventory = build_inventory(site())
    by_name = {p.label: p for p in inventory.profiles}
    assert by_name['All'].tags == ['native', 'built-in']  # the two un-profiled ports run it
    assert by_name['All'].detail['ports_using'] == 2
    assert by_name['Access Port VLAN 1 Home Auto'].detail['ports_using'] == 2
    assert 'unused' not in by_name['Access Port VLAN 1 Home Auto'].tags
    assert by_name['Trunk VLAN 255 Management'].tags == ['tagged', 'unused']
    assert by_name['Trunk VLAN 255 Management'].fields == ['tagged_networkconf_ids']
    assert all(p.key == f'profile:{p.object_id}' for p in inventory.profiles)


def test_an_excluded_source_is_listed_as_excluded() -> None:
    snap = site()
    snap.portconf.append(
        {
            '_id': '65b000000000000000000099',
            'name': 'Trunk all but home',
            'forward': 'customize',
            'native_networkconf_id': MGMT,
            'excluded_networkconf_ids': [SRC],
        }
    )
    [item] = [p for p in build_inventory(snap).profiles if p.object_id.endswith('99')]
    assert item.tags == ['excluded', 'unused']


def test_unprofiled_ports_are_the_ones_inheriting_all_with_tags_and_clients() -> None:
    ports = build_inventory(site()).unprofiled_ports
    assert [p.key for p in ports] == ['port:02:00:00:00:00:0d:1', 'port:02:00:00:00:00:0d:2']
    uplink, desk = ports
    assert uplink.tags == ['uplink', 'up']
    assert desk.tags == ['up']
    assert desk.detail['clients'] == ['desktop']
    assert desk.detail['inherited_profile_id'] == ALL_PROFILE
    assert uplink.object_id == SWITCH_2


def test_a_port_facing_another_unifi_device_is_tagged() -> None:
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_table'][1]['last_connection']['mac'] = '02:00:00:00:00:0a'
    [_, desk] = build_inventory(snap).unprofiled_ports
    assert 'faces-unifi-device' in desk.tags


def test_a_port_with_no_profile_anywhere_is_unprofiled() -> None:
    snap = site()
    first = next(d for d in snap.device if d['_id'] == SWITCH_1)
    del first['port_table'][1]['portconf_id']  # port 2: no override, no table profile
    keys = [p.key for p in build_inventory(snap).unprofiled_ports]
    assert 'port:02:00:00:00:00:0a:2' in keys


def test_overrides_naming_the_source() -> None:
    [override] = build_inventory(site()).overrides
    assert override.key == 'override:02:00:00:00:00:0d:3'
    assert override.fields == ['native_networkconf_id']


def test_wlans_settings_users_policies_and_clients() -> None:
    inventory = build_inventory(site())
    assert [w.label for w in inventory.wlans] == ['Home WiFi']
    by_key = {s.label: s for s in inventory.settings}
    assert set(by_key) == {'global_switch', 'ips', 'ether_lighting'}
    assert by_key['global_switch'].detail['paths'] == [
        'igmp_snooping.fast_leave_network_ids.0',
        'igmp_snooping.network_ids.0',
    ]
    assert by_key['ips'].fields == ['dns_filters', 'enabled_networks']
    assert [u.label for u in inventory.fixed_ips] == ['printer', 'nas', 'hub']
    assert [p.label for p in inventory.firewall_policies] == ['Home to IoT']
    assert sorted(c.label for c in inventory.clients) == ['desktop', 'laptop']


def test_devices_managing_on_the_source_by_id_or_by_address() -> None:
    snap = site()
    first = next(d for d in snap.device if d['_id'] == SWITCH_1)
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['mgmt_network_id'] = SRC
    del first['mgmt_network_id']  # 192.0.2.10 is inside the source subnet
    snap.device.append({'_id': 'gw', 'mac': '02:00:00:00:00:01', 'type': 'udm', 'ip': '192.0.2.1'})
    managed = build_inventory(snap).managed_devices
    assert [(m.object_id, m.tags) for m in managed] == [
        (SWITCH_1, ['inferred from its address']),
        (SWITCH_2, ['mgmt_network_id']),
    ]


def test_a_missing_firewall_read_lists_no_policies() -> None:
    assert build_inventory(site(firewall_policies=None)).firewall_policies == []


def test_references_walks_values_list_members_and_keys() -> None:
    value = {'a': [SRC, IOT], 'b': {'c': SRC, SRC: 1}, 'd': [{'e': SRC}]}
    assert references(value, SRC) == [('a', 0), ('b', 'c'), ('b', SRC), ('d', 0, 'e')]
    assert references(copy.deepcopy(value), 'none') == []


def test_items_lists_everything_once() -> None:
    inventory = build_inventory(site())
    keys = [i.key for i in inventory.items()]
    assert len(keys) == len(set(keys))
    assert f'profile:{ACCESS_HOME_AUTO}' in keys


def test_an_inline_native_override_is_not_unprofiled() -> None:
    """Network 9+ writes a port's settings inline: it names its network, it is an override."""
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_overrides'].append(
        {'port_idx': 2, 'forward': 'all', 'native_networkconf_id': SRC}
    )
    inventory = build_inventory(snap)
    assert [p.key for p in inventory.unprofiled_ports] == ['port:02:00:00:00:00:0d:1']
    assert 'override:02:00:00:00:00:0d:2' in [o.key for o in inventory.overrides]


def test_fixed_ips_bound_by_address_are_listed_without_a_field() -> None:
    """Network 11 writes most reservations with no network_id: they follow the subnet."""
    users = [
        {'_id': 'u1', 'use_fixedip': True, 'fixed_ip': '192.0.2.30', 'name': 'by-address'},
        {'_id': 'u2', 'use_fixedip': True, 'fixed_ip': '198.51.100.30', 'name': 'elsewhere'},
        {'_id': 'u3', 'use_fixedip': True, 'fixed_ip': '192.0.2.31', 'network_id': IOT},
    ]
    inventory = build_inventory(site(user=users))
    [item] = inventory.fixed_ips
    assert (item.label, item.tags, item.fields) == ('by-address', ['by-subnet'], [])
    assert inventory.counts()['fixed_ips_by_id'] == 0


def test_a_client_pinned_by_a_network_override_is_listed() -> None:
    users = [
        {
            '_id': 'u1',
            'name': 'pinned',
            'virtual_network_override_enabled': True,
            'virtual_network_override_id': SRC,
        },
        {
            '_id': 'u2',
            'name': 'off',
            'virtual_network_override_enabled': False,
            'virtual_network_override_id': SRC,
        },
    ]
    [item] = build_inventory(site(user=users)).client_overrides
    assert (item.key, item.fields) == ('client-override:u1', ['virtual_network_override_id'])
