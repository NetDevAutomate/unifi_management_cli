"""The contract recordings hold documentation values only (issue 108's class, closed for good).

Every MAC is locally administered under ``02:``, every IPv4 address is RFC 5737 or loopback,
and no string names the operator's site (``Office``, ``Shed``, ``Andy``, ``mbp``). The
detectors run over the raw JSON text, so a value hiding in an unexpected key is caught too.
"""

from __future__ import annotations

import ipaddress
import json
import pytest
import re
from pathlib import Path
from tests.contract.controller_stub import FIXTURE_FILES, FIXTURES, load_fixtures


MAC = re.compile(r'(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])')
IPV4 = re.compile(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])')
ALLOWED_NETWORKS = tuple(
    ipaddress.IPv4Network(n)
    for n in ('192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '127.0.0.1/32')
)
# A whole word, with an optional plural or possessive s ("Andys-mbp"); the mbps unit in
# wired_rate_mbps is not a word (underscore before, s and nothing after is fine, _ is not).
FORBIDDEN_NAMES = re.compile(r'(?<![a-z0-9_])(office|shed|andy|mbp)s?(?![a-z0-9_])', re.I)


def mac_problems(text: str) -> list[str]:
    return [m.group(0) for m in MAC.finditer(text) if not m.group(0).lower().startswith('02:')]


def ipv4_problems(text: str) -> list[str]:
    problems = []
    for m in IPV4.finditer(text):
        try:
            address = ipaddress.IPv4Address(m.group(0))
        except ValueError:
            continue  # a version string such as 7.1.26.15881
        if not any(address in network for network in ALLOWED_NETWORKS):
            problems.append(m.group(0))
    return problems


def name_problems(text: str) -> list[str]:
    return [m.group(1) for m in FORBIDDEN_NAMES.finditer(text)]


@pytest.mark.parametrize('name', FIXTURE_FILES)
def test_recording_holds_only_documentation_values(name: str) -> None:
    text = (FIXTURES / name).read_text(encoding='utf-8')
    assert mac_problems(text) == [], f'{name}: universally administered MAC'
    assert ipv4_problems(text) == [], f'{name}: address outside RFC 5737 / loopback'
    assert name_problems(text) == [], f'{name}: names the operator site'


def test_detectors_see_what_they_are_for() -> None:
    private = '.'.join(['10', '20', '30', '40'])  # built here, so no literal sits in the repo
    text = (
        f'00:00:5E:00:53:01 and 02:00:00:00:00:01; {private} and 192.0.2.10; '
        'Shed switch; v7.1.26.15881; wired_rate_mbps; Andys-mbp'
    )
    assert mac_problems(text) == ['00:00:5E:00:53:01']
    assert ipv4_problems(text) == [private]
    assert name_problems(text) == ['Shed', 'Andy', 'mbp']  # not the mbps unit


def test_recordings_keep_the_real_distribution() -> None:
    """The traps the fakes lacked: VPN and WAN networks without a VLAN, sparse overrides."""
    loaded = load_fixtures()
    purposes = [n['purpose'] for n in loaded['networkconf']]
    assert purposes.count('remote-user-vpn') == 5
    assert purposes.count('wan') == 2
    assert purposes.count('vlan-only') == 2
    assert all(
        'vlan' not in n
        for n in loaded['networkconf']
        if n['purpose'] in ('remote-user-vpn', 'wan')
    )
    home = next(n for n in loaded['networkconf'] if n['name'] == 'Home LAN')
    assert home['vlan_enabled'] is False and 'vlan' not in home
    assert len(loaded['portconf']) >= 20
    [device] = loaded['device']
    assert sorted(o['port_idx'] for o in device['port_overrides']) == [1, 3, 5]
    assert len(device['port_table']) == 5 and 'cfgversion' in device
    uplink = next(p for p in device['port_table'] if p['port_idx'] == 5)
    assert uplink['is_uplink'] is True and device['uplink']['port_idx'] == 5
    [client] = loaded['sta']
    assert (client['sw_port'], client['vlan'], client['mac']) == (1, 1, '02:00:00:00:00:0b')


def test_every_recording_is_valid_json_with_a_list_root() -> None:
    for name in FIXTURE_FILES:
        data = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
        assert isinstance(data, list) and data, name


def test_fixture_directory_holds_only_the_recordings() -> None:
    assert sorted(p.name for p in Path(FIXTURES).iterdir()) == sorted(FIXTURE_FILES)
