"""Tests for the third-party switch edge audit.

The fixture models a MikroTik-style switch (chassis ``CRS``, management port MAC four
above it) dual-homed to two UniFi 10G switches, with its management port on a 1G PoE
switch, two NAS NICs behind it, and the three down ports in another room that still
remember it. Every MAC is locally administered; names and addresses are placeholders.
"""

from __future__ import annotations

from unifi_mapper.analysis.third_party_switch import (
    MAC_NEIGHBOURHOOD,
    audit_third_party_switch_from_data,
)


CRS = '02:00:de:00:00:f8'
CRS_MGMT = '02:00:de:00:00:fc'  # four above the chassis: the switch's own 1G port
OTHER_MIKROTIK = '02:00:de:00:09:00'  # same OUI, far away: a different box
XG_A = '02:00:17:00:00:01'
XG_B = '02:00:17:00:00:02'
POE = '02:00:19:00:00:01'
OLD_ROOM = '02:00:19:00:00:02'
NAS_A = '02:00:bb:00:00:01'
NAS_B = '02:00:bb:00:00:02'
LAPTOP = '02:00:cc:00:00:01'

HOME = {'_id': 'net-home', 'name': 'Home', 'vlan_enabled': False, 'purpose': 'corporate'}
MGMT = {
    '_id': 'net-mgmt',
    'name': 'Mgmt',
    'vlan_enabled': True,
    'vlan': 255,
    'purpose': 'corporate',
}
IOT = {'_id': 'net-iot', 'name': 'IoT', 'vlan_enabled': True, 'vlan': 20, 'purpose': 'corporate'}
VPN = {'_id': 'net-vpn', 'name': 'VPN', 'vlan_enabled': False, 'purpose': 'remote-user-vpn'}
NETWORKS = [HOME, MGMT, IOT, VPN]

TRUNK_HOME_10G = {
    '_id': 'prof-home-10g',
    'name': 'Trunk Home 10G',
    'forward': 'all',
    'native_networkconf_id': 'net-home',
    'autoneg': False,
    'speed': 10000,
}
TRUNK_MGMT_10G = {
    '_id': 'prof-mgmt-10g',
    'name': 'Trunk Mgmt 10G',
    'forward': 'customize',
    'native_networkconf_id': 'net-mgmt',
    'tagged_networkconf_ids': ['net-home', 'net-iot'],
    'autoneg': False,
    'speed': 10000,
}
ACCESS_MGMT = {
    '_id': 'prof-mgmt-access',
    'name': 'Access Mgmt Auto',
    'forward': 'native',
    'native_networkconf_id': 'net-mgmt',
    'autoneg': True,
}
PROFILES = [TRUNK_HOME_10G, TRUNK_MGMT_10G, ACCESS_MGMT]


def _switch(mac: str, name: str, ports: list[dict], lldp: list[dict] | None = None) -> dict:
    return {
        '_id': f'dev-{mac}',
        'mac': mac,
        'name': name,
        'type': 'usw',
        'state': 1,
        'port_table': ports,
        'lldp_table': lldp or [],
    }


def _port(
    idx: int,
    profile: str,
    *,
    up: bool = True,
    speed: int = 10000,
    media: str = '10GE',
    last_mac: str | None = None,
    name: str | None = None,
    **extra,
) -> dict:
    p = {
        'port_idx': idx,
        'name': name or f'Port {idx}',
        'up': up,
        'speed': speed if up else 0,
        'media': media,
        'autoneg': True,
        'full_duplex': up,
        'stp_state': 'forwarding' if up else 'disabled',
        'portconf_id': profile,
        'rx_errors': 0,
        'tx_errors': 0,
        'link_down_count': 1,
    }
    if last_mac:
        p['last_connection'] = {'mac': last_mac}
    p.update(extra)
    return p


def _lldp(idx: int, chassis: str, port_id: str) -> dict:
    return {'local_port_idx': idx, 'chassis_id': chassis, 'port_id': port_id}


def _devices() -> list[dict]:
    return [
        _switch(
            XG_A,
            'Aggregation A',
            [_port(5, 'prof-mgmt-10g', last_mac=CRS), _port(4, 'prof-home-10g', up=False)],
            [_lldp(5, CRS, 'ether1')],
        ),
        _switch(
            XG_B,
            'Aggregation B',
            [_port(3, 'prof-home-10g', last_mac=CRS)],
            [_lldp(3, CRS, 'ether4')],
        ),
        _switch(
            POE,
            'PoE Switch',
            [_port(5, 'prof-mgmt-access', speed=1000, media='GE', last_mac=CRS_MGMT)],
            [_lldp(5, CRS, 'ether5')],
        ),
        _switch(
            OLD_ROOM,
            'Old Room Switch',
            [
                _port(
                    3,
                    'prof-mgmt-access',
                    up=False,
                    media='2P5GE',
                    last_mac=CRS,
                    name='MikroTik management',
                ),
                _port(5, 'prof-home-10g', up=False, media='2P5GE'),
            ],
        ),
    ]


def _clients() -> list[dict]:
    return [
        # The switch's own client record is STALE: stat/sta still places it on the old
        # room's down port 5 while LLDP shows it live on Aggregation A. Real controller
        # behaviour after a move; the audit must trust LLDP, not the placement.
        {
            'mac': CRS,
            'hostname': 'stale-laptop-alias',
            'sw_mac': OLD_ROOM,
            'sw_port': 5,
            'ip': '192.0.2.251',
            'oui': 'MikroTik',
            'network': 'Mgmt',
            'vlan': 255,
        },
        {
            'mac': CRS_MGMT,
            'name': 'CRS management',
            'sw_mac': POE,
            'sw_port': 5,
            'fixed_ip': '192.0.2.252',
            'oui': 'MikroTik',
        },
        # Behind the switch: the controller models it as an unmanaged node.
        {
            'mac': NAS_A,
            'hostname': 'nas-01',
            'sw_mac': CRS,
            'sw_port': None,
            'ip': '192.0.2.51',
            'network': 'Home',
            'wired_rate_mbps': 10000,
        },
        # Also stale on the old room's down port, next to the switch itself.
        {
            'mac': NAS_B,
            'hostname': 'nas-01',
            'sw_mac': OLD_ROOM,
            'sw_port': 5,
            'ip': None,
            'network_id': 'net-mgmt',
            'vlan': 255,
            'wired_rate_mbps': 10000,
        },
        # Unrelated: a laptop on a live port of another switch.
        {'mac': LAPTOP, 'hostname': 'laptop', 'sw_mac': XG_B, 'sw_port': 1},
        # Another MikroTik elsewhere with the same OUI: must not become a member.
        {
            'mac': OTHER_MIKROTIK,
            'hostname': 'hap-upstairs',
            'sw_mac': XG_B,
            'sw_port': 1,
            'oui': 'MikroTik',
        },
    ]


def _audit(identifier: str):
    return audit_third_party_switch_from_data(
        _devices(), _clients(), PROFILES, NETWORKS, identifier
    )


def test_resolves_by_chassis_mac_in_any_notation_and_groups_its_own_ports() -> None:
    report = _audit(CRS.upper().replace(':', '-'))
    assert report.resolved is True
    assert report.chassis_mac == CRS
    assert report.member_macs == [CRS, CRS_MGMT]
    assert OTHER_MIKROTIK not in report.member_macs
    assert report.names == ['stale-laptop-alias', 'CRS management']
    assert report.oui == 'MikroTik'
    assert report.ips == ['192.0.2.251', '192.0.2.252']


def test_resolves_by_member_mac_alias_hostname_and_lldp_system_name() -> None:
    assert _audit(CRS_MGMT).chassis_mac == CRS
    assert _audit('crs management').chassis_mac == CRS
    assert _audit('STALE-LAPTOP').chassis_mac == CRS
    assert _audit('mikrotik').chassis_mac == CRS, 'the vendor (oui) field is searched too'
    devices = _devices()
    devices[0]['lldp_table'][0]['system_name'] = 'crs304-shed'
    report = audit_third_party_switch_from_data(devices, _clients(), PROFILES, NETWORKS, 'crs304')
    assert report.chassis_mac == CRS
    assert report.candidates[0]['matched_by'] == [
        {'how': 'lldp_system_name', 'value': 'crs304-shed'}
    ]


def test_unresolved_and_ambiguous_identifiers_are_reported_not_guessed() -> None:
    report = _audit('no such thing')
    assert report.resolved is False
    assert report.findings[0].code == 'NOT_RESOLVED'
    assert report.validation_passed is False

    # A second MikroTik chassis appears over LLDP: the vendor query now matches two boxes.
    devices = _devices()
    devices[1]['lldp_table'].append(_lldp(1, OTHER_MIKROTIK, 'ether1'))
    clients = _clients() + [{'mac': '02:00:ee:00:00:01', 'sw_mac': OTHER_MIKROTIK, 'sw_port': 2}]
    report = audit_third_party_switch_from_data(devices, clients, PROFILES, NETWORKS, 'mikrotik')
    assert report.resolved is False
    assert report.findings[0].code == 'AMBIGUOUS'
    assert {c['chassis_mac'] for c in report.candidates} == {CRS, OTHER_MIKROTIK}
    assert report.findings[0].message.endswith('matched 2 chassis MACs; pass one of them')


def test_adopted_unifi_devices_are_never_a_third_party_switch() -> None:
    report = _audit(XG_A)
    assert report.resolved is False


def test_live_facing_ports_carry_speed_profile_vlans_and_remote_port() -> None:
    report = _audit(CRS)
    ports = {(p.switch, p.port_idx): p for p in report.facing_ports}
    assert set(ports) == {('Aggregation A', 5), ('Aggregation B', 3), ('PoE Switch', 5)}

    a = ports[('Aggregation A', 5)]
    assert a.evidence == 'lldp' and a.remote_port_id == 'ether1'
    assert a.speed_mbps == 10000 and a.media == '10GE' and a.media_speed_mbps == 10000
    assert a.forced_speed_mbps == 10000
    assert a.profile_name == 'Trunk Mgmt 10G' and a.forward == 'customize'
    assert a.native_network is not None
    assert (a.native_network.name, a.native_network.vlan) == ('Mgmt', 255)
    assert [(n.name, n.vlan) for n in a.tagged_networks] == [('IoT', 20), ('Home', None)]
    assert a.carries_all_tagged is False
    assert a.other_clients == []

    b = ports[('Aggregation B', 3)]
    assert b.remote_port_id == 'ether4'
    assert b.native_network is not None
    assert (b.native_network.name, b.native_network.vlan) == ('Home', None)
    assert b.carries_all_tagged is True
    assert [(n.name, n.vlan) for n in b.tagged_networks] == [('IoT', 20), ('Mgmt', 255)]

    mgmt = ports[('PoE Switch', 5)]
    assert mgmt.remote_port_id == 'ether5' and mgmt.speed_mbps == 1000 and mgmt.media == 'GE'
    assert mgmt.forced_speed_mbps is None and mgmt.profile_name == 'Access Mgmt Auto'


def test_down_ports_are_remembered_and_their_client_placements_called_stale() -> None:
    report = _audit(CRS)
    assert report.remembered_on == [('Old Room Switch', 3), ('Old Room Switch', 5)]
    stale = {(s.switch, s.port_idx, s.mac) for s in report.stale_placements}
    assert stale == {('Old Room Switch', 5, CRS), ('Old Room Switch', 5, NAS_B)}
    by_code = {f.code: f for f in report.findings}
    assert 'STALE_CLIENT_PLACEMENT' in by_code
    assert 'stale-laptop-alias on Old Room Switch p5' in by_code['STALE_CLIENT_PLACEMENT'].message
    assert 'NO_LIVE_PORT' not in by_code
    # The laptop on a live port of another switch has nothing to do with the switch.
    assert all(s.mac != LAPTOP for s in report.stale_placements)


def test_clients_behind_the_switch_come_from_sw_mac() -> None:
    report = _audit(CRS)
    behind = {c.mac: c for c in report.clients_behind}
    assert set(behind) == {NAS_A}, 'the NIC the controller still places on the old port is not'
    assert behind[NAS_A].network == 'Home' and behind[NAS_A].ip == '192.0.2.51'
    assert behind[NAS_A].wired_rate_mbps == 10000 and behind[NAS_A].sw_port is None
    assert behind[NAS_A].vlan is None and behind[NAS_A].name == 'nas-01'

    clients = _clients()
    clients[3].update({'sw_mac': CRS, 'sw_port': None})  # NAS_B seen behind the switch again
    report = audit_third_party_switch_from_data(_devices(), clients, PROFILES, NETWORKS, CRS)
    behind = {c.mac: c for c in report.clients_behind}
    assert behind[NAS_B].vlan == 255 and behind[NAS_B].network == 'Mgmt'


def test_dual_homing_and_native_vlan_mismatch_are_warnings_pointing_at_rstp() -> None:
    report = _audit(CRS)
    by_code = {f.code: f for f in report.findings}
    assert by_code['MULTI_HOMED'].severity == 'WARNING'
    assert '3 live UniFi ports' in by_code['MULTI_HOMED'].message
    assert 'RSTP' in by_code['MULTI_HOMED'].message
    assert 'get_routeros_overview' in by_code['MULTI_HOMED'].recommendation
    mismatch = by_code['NATIVE_VLAN_MISMATCH']
    assert 'Aggregation A p5 <- ether1 -> Mgmt (VLAN 255)' in mismatch.message
    assert 'Aggregation B p3 <- ether4 -> Home (untagged)' in mismatch.message
    assert 'management-only port' in mismatch.recommendation
    assert report.validation_passed is True, 'warnings, not criticals'


def test_a_10g_port_linked_at_1g_is_flagged_as_below_media() -> None:
    devices = _devices()
    devices[0]['port_table'][0]['speed'] = 1000
    report = audit_third_party_switch_from_data(devices, _clients(), PROFILES, NETWORKS, CRS)
    below = [f for f in report.findings if f.code == 'LINKED_BELOW_MEDIA']
    assert len(below) == 1 and below[0].severity == 'WARNING'
    assert 'linked at 1000 Mbps while the profile forces 10000 Mbps' in below[0].message
    assert '(remote port ether1)' in below[0].message

    devices[0]['port_table'][0]['speed'] = 100
    report = audit_third_party_switch_from_data(devices, _clients(), PROFILES, NETWORKS, CRS)
    below = [f for f in report.findings if f.code == 'LINKED_BELOW_MEDIA']
    assert below[0].severity == 'CRITICAL' and report.validation_passed is False


def test_single_homed_switch_gets_an_ok_finding() -> None:
    devices = [_devices()[0]]
    devices[0]['port_table'][0]['up'] = True
    clients = [c for c in _clients() if c['mac'] in (CRS, NAS_A)]
    report = audit_third_party_switch_from_data(devices, clients, PROFILES, NETWORKS, CRS)
    assert [f.code for f in report.findings] == ['SINGLE_HOMED_OK']
    assert len(report.facing_ports) == 1


def test_no_live_port_is_a_warning_naming_the_remembered_ports() -> None:
    devices = _devices()
    for device in devices:
        device['lldp_table'] = []
        for port in device['port_table']:
            port['up'] = False
            port['speed'] = 0
    clients = [{'mac': NAS_A, 'sw_mac': CRS}, {'mac': CRS, 'sw_mac': XG_A, 'sw_port': 5}]
    report = audit_third_party_switch_from_data(devices, clients, PROFILES, NETWORKS, CRS)
    assert report.resolved is True, 'a bridge with clients behind it resolves without LLDP'
    assert report.facing_ports == []
    finding = report.findings[0]
    assert finding.code == 'NO_LIVE_PORT'
    assert 'Aggregation A p5' in finding.message and 'Old Room Switch p3' in finding.message


def test_mac_neighbourhood_is_a_small_window() -> None:
    assert MAC_NEIGHBOURHOOD == 16
    far = {'mac': OTHER_MIKROTIK, 'sw_mac': XG_B, 'sw_port': 1, 'oui': 'MikroTik'}
    report = audit_third_party_switch_from_data(
        _devices(), [far, *_clients()], PROFILES, NETWORKS, CRS
    )
    assert OTHER_MIKROTIK not in report.member_macs
