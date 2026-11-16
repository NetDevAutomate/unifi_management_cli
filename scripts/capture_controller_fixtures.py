#!/usr/bin/env python3
"""Record a controller's ports data as scrubbed contract fixtures (issue 109).

Maintainer tooling, run by hand on the operator's machine and never by a test or CI. It GETs
the four endpoints the ports tools read (``stat/device``, ``rest/portconf``,
``rest/networkconf``, ``stat/sta``) through the read-only guard, so nothing but a GET can leave
the host, then scrubs every record before writing ``tests/contract/fixtures/controller/*.json``:

- MAC addresses become locally administered ``02:00:00:xx:xx:xx`` values, one per real MAC,
  consistent across every file (the client's ``sw_mac`` still names the switch).
- IPv4 addresses and subnets move into RFC 5737 (``192.0.2.0/24``, ``198.51.100.0/24``,
  ``203.0.113.0/24``), one documentation address per real one.
- Device, client and site names become generic (``Switch 1``, ``Client 1``) and port labels
  become ``Port <idx>``; product model codes, network names and profile names stay, because
  the naming standard and the VLAN resolution rules are what the suite tests.
- Secret-bearing keys (``x_*``, anything the redactor strips) are removed.
- ``_id`` values are kept: they are opaque ObjectIds and the plan carries them.

The output is committed only after a human reads it; ``tests/contract/
test_fixtures_are_scrubbed.py`` then fails on anything the scrub missed. Usage::

    uv run python scripts/capture_controller_fixtures.py --i-am-on-the-operator-machine
        [--config PATH] [--out DIR] [--max-devices N]

Then ``uv run python scripts/contract_manifest.py --write`` and review the diff.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / 'tests' / 'contract' / 'fixtures' / 'controller'
ENDPOINTS = {
    'device': 'stat/device',
    'portconf': 'rest/portconf',
    'networkconf': 'rest/networkconf',
    'sta': 'stat/sta',
}
MAC_RE = re.compile(r'^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$')
IPV4_RE = re.compile(r'^(\d{1,3}(?:\.\d{1,3}){3})(/\d{1,2})?$')
DOC_NETWORKS = ('192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24')
#: Keys whose string values are replaced by a generic name per record kind.
NAME_KEYS = frozenset({'name', 'hostname', 'display_name', 'device_name', 'desc'})
#: Keys whose values are dropped outright (secrets or operator identity, never shape).
DROP_KEYS = frozenset(
    {
        'x_authkey',
        'x_ssh_password',
        'x_ssh_hostkey_fingerprint',
        'x_fingerprint',
        'x_inform_authkey',
        'x_passphrase',
        'x_vwire_key',
        'x_wep',
        'x_ipsec_pre_shared_key',
        'x_wireguard_private_key',
        'x_shared_client_crt',
        'x_shared_client_key',
        'x_ca_crt',
        'x_ca_key',
        'x_server_crt',
        'x_server_key',
        'serial',
        'anon_id',
        'ssh_session_table',
        'user_num_sta',
        'snmp_location',
        'snmp_contact',
        'wlangroup_id_na',
        'wlangroup_id_ng',
    }
)
#: Record kinds whose ``name`` is a site name (a room, owner or place), not a product string.
NAMED_KINDS = {'device': 'Switch', 'sta': 'Client'}


class Scrubber:
    """Stateful: the same real MAC or address maps to the same documentation value."""

    def __init__(self) -> None:
        """Start with empty maps and the documentation address pool."""
        self._macs: dict[str, str] = {}
        self._ips: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._ip_pool = [
            str(host)
            for network in DOC_NETWORKS
            for host in ipaddress.IPv4Network(network).hosts()
        ]

    def mac(self, value: str) -> str:
        """The locally administered stand-in for ``value``; one output per distinct input."""
        key = value.lower().replace('-', ':')
        if key not in self._macs:
            n = len(self._macs) + 1
            self._macs[key] = (
                f'02:00:00:{(n >> 16) & 0xFF:02x}:{(n >> 8) & 0xFF:02x}:{n & 0xFF:02x}'
            )
        return self._macs[key]

    def ip(self, value: str) -> str:
        """The documentation-range stand-in for an address or subnet; other text passes."""
        match = IPV4_RE.match(value)
        if not match:
            return value
        address, prefix = match.groups()
        try:
            parsed = ipaddress.IPv4Address(address)
        except ValueError:
            return value
        if parsed.is_loopback or any(parsed in ipaddress.IPv4Network(n) for n in DOC_NETWORKS):
            return value
        if address not in self._ips:
            if not self._ip_pool:
                raise RuntimeError('more distinct addresses than the documentation ranges hold')
            self._ips[address] = self._ip_pool.pop(0)
        return self._ips[address] + (prefix or '')

    def name(self, kind: str, value: str) -> str:
        """A generic ``<Label> <n>`` for a device or client name, numbered per kind."""
        key = (kind, value)
        label = NAMED_KINDS.get(kind, 'Name')
        if key not in self._names:
            n = sum(1 for k in self._names if k[0] == kind) + 1
            self._names[key] = f'{label} {n}'
        return self._names[key]

    def record(self, kind: str, node: Any, *, in_port: bool = False) -> Any:
        """Scrub one parsed JSON node of ``kind`` (an endpoint name) recursively."""
        if isinstance(node, list):
            return [self.record(kind, item, in_port=in_port) for item in node]
        if not isinstance(node, dict):
            return self._scalar(node)
        is_port = in_port or 'port_idx' in node
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in DROP_KEYS or key.startswith('x_'):
                continue
            if isinstance(value, str) and MAC_RE.match(value):
                out[key] = self.mac(value)
            elif isinstance(value, str) and IPV4_RE.match(value):
                out[key] = self.ip(value)
            elif key == 'name' and 'port_idx' in node and isinstance(value, str):
                out[key] = f'Port {node["port_idx"]}'
            elif (
                key in NAME_KEYS and isinstance(value, str) and kind in NAMED_KINDS and not is_port
            ):
                out[key] = self.name(kind, value)
            elif isinstance(value, (dict, list)):
                out[key] = self.record(kind, value, in_port=is_port)
            else:
                out[key] = self._scalar(value)
        return out

    def _scalar(self, value: Any) -> Any:
        if isinstance(value, str):
            if MAC_RE.match(value):
                return self.mac(value)
            if IPV4_RE.match(value):
                return self.ip(value)
        return value


def scrub(captures: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Scrub the four captures together, so identifiers stay consistent across files."""
    scrubber = Scrubber()
    # Devices first so the switch MACs get the lowest numbers; clients then refer to them.
    order = ['device', 'sta', 'networkconf', 'portconf']
    out: dict[str, list[dict[str, Any]]] = {}
    for kind in order:
        if kind in captures:
            out[kind] = scrubber.record(kind, copy.deepcopy(captures[kind]))
    return out


def select_devices(devices: list[dict[str, Any]], max_devices: int) -> list[dict[str, Any]]:
    """Keep switches only (records with a ``port_table``), smallest first, ``max_devices`` max."""
    switches = [
        d for d in devices if isinstance(d.get('port_table'), list) and d.get('port_table')
    ]
    switches.sort(key=lambda d: (len(d['port_table']), str(d.get('mac'))))
    return switches[:max_devices]


async def capture(config: str | None) -> dict[str, list[dict[str, Any]]]:
    """GET the four endpoints through the read-only guard (never anything else)."""
    import httpx
    from unifi_mapper.core.utils.auth import get_credentials
    from unifi_mapper.core.utils.client import UniFiClient
    from unifi_mapper.core.utils.readonly import ReadOnlyAsyncTransport

    if config:
        from unifi_mapper.cli import load_env_from_config

        load_env_from_config(config)
    credentials = await get_credentials()
    guard = ReadOnlyAsyncTransport(
        httpx.AsyncHTTPTransport(verify=credentials.verify_ssl), site=credentials.site
    )
    captured: dict[str, list[dict[str, Any]]] = {}
    async with UniFiClient(credentials, transport=guard) as client:
        for kind, endpoint in ENDPOINTS.items():
            data = await client.get(client.build_path(endpoint))
            captured[kind] = data if isinstance(data, list) else []
    return captured


def main(argv: list[str] | None = None) -> int:
    """Capture, scrub and write; refuse without the operator flag."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument(
        '--i-am-on-the-operator-machine',
        action='store_true',
        help='required: this reads the live controller (GETs only) and must never run in CI',
    )
    parser.add_argument('--config', help='env file with the controller credentials')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT, help='fixture directory')
    parser.add_argument(
        '--max-devices', type=int, default=1, help='switches to keep (smallest first)'
    )
    args = parser.parse_args(argv)
    if not args.i_am_on_the_operator_machine:
        print(
            'refusing: this script reads a live controller. Run it yourself with '
            '--i-am-on-the-operator-machine, review the output, then commit.',
            file=sys.stderr,
        )
        return 2
    if os.environ.get('CI'):
        print('refusing: CI is set; the capture is a human-run step', file=sys.stderr)
        return 2
    captured = asyncio.run(capture(args.config))
    captured['device'] = select_devices(captured.get('device', []), args.max_devices)
    kept = {d.get('mac') for d in captured['device']}
    captured['sta'] = [c for c in captured.get('sta', []) if c.get('sw_mac') in kept]
    scrubbed = scrub(captured)
    args.out.mkdir(parents=True, exist_ok=True)
    for kind, records in scrubbed.items():
        path = args.out / f'{kind}.json'
        path.write_text(json.dumps(records, indent=2) + '\n', encoding='utf-8')
        print(f'wrote {path} ({len(records)} records)')
    print('next: uv run python scripts/contract_manifest.py --write; then read the diff')
    return 0


if __name__ == '__main__':
    sys.exit(main())
