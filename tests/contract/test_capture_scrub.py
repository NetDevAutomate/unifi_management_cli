"""The capture script's scrub: what it changes, what it keeps, and that it refuses to run blind.

The live capture itself is never run here (it needs the operator's controller); only the pure
``scrub`` and the refusal are tested. Real-looking inputs are built at run time so no private
address or universal MAC literal sits in the repository.
"""

from __future__ import annotations

import pytest
from tests.contract.test_fixtures_are_scrubbed import ipv4_problems, mac_problems, name_problems
from tests.script_modules import load_script
from typing import Any


def _mac(*octets: int) -> str:
    return ':'.join(f'{o:02x}' for o in octets)


def _ip(*parts: int, prefix: int | None = None) -> str:
    text = '.'.join(str(p) for p in parts)
    return f'{text}/{prefix}' if prefix is not None else text


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201 - a loaded module
    return load_script('capture_controller_fixtures', monkeypatch)


def _site() -> dict[str, list[dict[str, Any]]]:
    switch, gateway, laptop = (
        _mac(0xF4, 0xE2, 0xC6, 1, 2, 3),
        _mac(0x74, 0xAC, 0xB9, 4, 5, 6),
        _mac(0x3C, 0x22, 0xFB, 7, 8, 9),
    )
    return {
        'device': [
            {
                '_id': '650000000000000000000d01',
                'mac': switch,
                'name': 'Andys Shed Switch',
                'model': 'USWED35',
                'ip': _ip(192, 168, 125, 7),
                'serial': 'SERIAL-0001',
                'x_authkey': 'secret-authkey',  # pragma: allowlist secret
                'x_ssh_password': 'secret-ssh',  # pragma: allowlist secret
                'uplink': {'uplink_mac': gateway, 'uplink_remote_port': 7},
                'lldp_table': [{'chassis_id': gateway, 'port_idx': 5}],
                'port_table': [
                    {'port_idx': 1, 'name': 'Office PC', 'last_connection': {'mac': laptop}},
                    {'port_idx': 5, 'name': 'Uplink', 'is_uplink': True},
                ],
                'port_overrides': [{'port_idx': 1, 'name': 'Office PC', 'portconf_id': 'p1'}],
            }
        ],
        'sta': [
            {
                'mac': laptop,
                'hostname': 'andys-mbp',
                'name': 'Andy MBP',
                'sw_mac': switch,
                'sw_port': 1,
                'ip': _ip(192, 168, 125, 161),
                'vlan': 1,
                'network': 'Home LAN',
            }
        ],
        'networkconf': [
            {
                '_id': 'n1',
                'name': 'Home LAN',
                'purpose': 'corporate',
                'ip_subnet': _ip(192, 168, 125, 254, prefix=24),
                'dhcpd_start': _ip(192, 168, 125, 10),
                'dhcpd_stop': _ip(192, 168, 125, 200),
                'x_ipsec_pre_shared_key': 'psk',  # pragma: allowlist secret
            },
            {
                '_id': 'n2',
                'name': 'WireGuard Server',
                'purpose': 'remote-user-vpn',
                'ip_subnet': _ip(10, 8, 0, 1, prefix=24),
            },
        ],
        'portconf': [
            {
                '_id': 'p1',
                'name': 'Trunk VLAN 1 Home 2.5 Gbps',
                'forward': 'all',
                'native_networkconf_id': 'n1',
            },
        ],
    }


def test_scrub_output_passes_the_fixture_detectors(script) -> None:  # noqa: ANN001
    import json

    out = script.scrub(_site())
    text = json.dumps(out)
    assert mac_problems(text) == []
    assert ipv4_problems(text) == []
    assert name_problems(text) == []
    assert 'secret' not in text and 'psk' not in text and 'x_authkey' not in text
    assert 'SERIAL-0001' not in text  # the serial is dropped


def test_scrub_keeps_identifiers_consistent_and_shape_intact(script) -> None:  # noqa: ANN001
    site = _site()
    out = script.scrub(site)
    [device] = out['device']
    [client] = out['sta']
    assert client['sw_mac'] == device['mac'] == '02:00:00:00:00:01'
    assert device['uplink']['uplink_mac'] == device['lldp_table'][0]['chassis_id']
    assert device['port_table'][0]['last_connection']['mac'] == client['mac']
    assert device['_id'] == '650000000000000000000d01'  # ids are opaque and kept
    assert device['model'] == 'USWED35'  # product strings stay
    assert device['name'] == 'Switch 1' and client['hostname'] == 'Client 1'
    # Port labels name rooms, so they go; network and profile names are what the suite tests.
    assert device['port_table'][0]['name'] == 'Port 1'
    assert device['port_overrides'][0]['name'] == 'Port 1'
    assert device['port_table'][1]['name'] == 'Port 5'
    assert [n['name'] for n in out['networkconf']] == ['Home LAN', 'WireGuard Server']
    assert out['portconf'][0]['name'] == 'Trunk VLAN 1 Home 2.5 Gbps'
    # Addresses move into the documentation ranges, one per real address, prefix kept.
    home = out['networkconf'][0]
    assert home['ip_subnet'].endswith('/24') and home['ip_subnet'].startswith('192.0.2.')
    assert home['dhcpd_start'] != home['dhcpd_stop']
    assert out['networkconf'][1]['ip_subnet'].endswith('/24')
    assert site['device'][0]['mac'] != device['mac']  # the input was not mutated
    assert 'x_authkey' in site['device'][0]


def test_scrub_leaves_documentation_values_alone(script) -> None:  # noqa: ANN001
    scrubber = script.Scrubber()
    assert scrubber.ip('192.0.2.10') == '192.0.2.10'
    assert scrubber.ip('127.0.0.1') == '127.0.0.1'
    assert scrubber.ip('7.1.26.15881') == '7.1.26.15881'  # a version string, not an address
    assert scrubber.ip('not-an-ip') == 'not-an-ip'
    assert scrubber.mac('AA-BB-CC-DD-EE-FF') == scrubber.mac('aa:bb:cc:dd:ee:ff')


def test_select_devices_keeps_the_smallest_switches(script) -> None:  # noqa: ANN001
    devices = [
        {'mac': 'a', 'port_table': [{} for _ in range(24)]},
        {'mac': 'b', 'port_table': [{} for _ in range(5)]},
        {'mac': 'c', 'type': 'uap'},  # no port table: not a switch
        {'mac': 'd', 'port_table': []},
    ]
    assert [d['mac'] for d in script.select_devices(devices, 1)] == ['b']
    assert [d['mac'] for d in script.select_devices(devices, 5)] == ['b', 'a']


def test_main_refuses_without_the_operator_flag_and_under_ci(
    script, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:  # noqa: ANN001
    async def _never(config: str | None) -> dict[str, Any]:
        raise AssertionError('the live capture must not run')

    monkeypatch.setattr(script, 'capture', _never)
    assert script.main([]) == 2
    assert '--i-am-on-the-operator-machine' in capsys.readouterr().err
    monkeypatch.setenv('CI', 'true')
    assert script.main(['--i-am-on-the-operator-machine']) == 2
    assert 'CI is set' in capsys.readouterr().err
