"""A fake RouterOS 7 REST API as an in-process ``requests`` adapter (no sockets).

``tests/conftest.py`` refuses every real socket connect and ``HTTPAdapter.send`` in a unit
test, so the fake is a ``requests.adapters.BaseAdapter`` mounted on a ``requests.Session``:
the client code runs unchanged, nothing leaves the process, and every request it would have
sent is recorded as ``(method, path)``.

It serves canned tables under ``/rest/...`` with HTTP Basic auth, answers ``POST
.../monitor`` with ``once``, returns 404 for an unknown table, 405 for any other method, and
can be told to be ``unreachable`` (raises ``requests.exceptions.ConnectionError`` like a
device that is off or filtered).

The canned device is a four-port 10G switch plus a 1G management port, as a MikroTik
CRS304 looks from the REST API: ``ether1`` uplink (trunk), ``ether2`` and ``ether3`` host
ports with different pvids, ``ether4`` down, ``ether5`` management outside the bridge.
Every MAC is locally administered and every address is documentation space.
"""

from __future__ import annotations

import base64
import json
import requests
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import urlsplit


USER = 'reader'
PASSWORD = 'unit-test-reader-value'  # pragma: allowlist secret
BASE_URL = 'http://192.0.2.252'

UPLINK_PEER = '02:00:aa:00:00:01'
NAS_NIC_A = '02:00:bb:00:00:01'
NAS_NIC_B = '02:00:bb:00:00:02'
MGMT_PEER = '02:00:aa:00:00:02'
CRS_MAC = '02:00:cc:00:00:01'

TABLES: dict[str, Any] = {
    'system/identity': {'name': 'crs-test'},
    'system/resource': {
        'uptime': '1w2d3h4m5s',
        'version': '7.16.1 (stable)',
        'board-name': 'CRS304-4XG-IN',
        'architecture-name': 'arm64',
        'cpu-load': '3',
    },
    'system/routerboard': {'model': 'CRS304-4XG-IN', 'routerboard': 'true'},
    'interface': [
        {
            '.id': '*1',
            'name': 'ether1',
            'type': 'ether',
            'mac-address': CRS_MAC,
            'running': 'true',
            'disabled': 'false',
            'link-downs': '3',
            'last-link-up-time': '2026-10-27 14:17:09',
            'comment': 'uplink to Flex XG A',
        },
        {
            '.id': '*2',
            'name': 'ether2',
            'type': 'ether',
            'running': 'true',
            'disabled': 'false',
            'link-downs': '0',
            'comment': 'NAS eth0',
        },
        {
            '.id': '*3',
            'name': 'ether3',
            'type': 'ether',
            'running': 'true',
            'disabled': 'false',
            'link-downs': '1',
            'comment': 'NAS eth1',
        },
        {
            '.id': '*4',
            'name': 'ether4',
            'type': 'ether',
            'running': 'false',
            'disabled': 'false',
            'link-downs': '0',
        },
        {
            '.id': '*5',
            'name': 'ether5',
            'type': 'ether',
            'running': 'true',
            'disabled': 'false',
            'link-downs': '2',
            'comment': 'management',
        },
        {'.id': '*6', 'name': 'bridge', 'type': 'bridge', 'running': 'true', 'disabled': 'false'},
    ],
    'interface/ethernet': [
        {
            '.id': '*1',
            'name': 'ether1',
            'default-name': 'ether1',
            'auto-negotiation': 'true',
            'mac-address': CRS_MAC,
            'disabled': 'false',
            'comment': 'uplink to Flex XG A',
        },
        {
            '.id': '*2',
            'name': 'ether2',
            'default-name': 'ether2',
            'auto-negotiation': 'true',
            'disabled': 'false',
            'comment': 'NAS eth0',
        },
        {
            '.id': '*3',
            'name': 'ether3',
            'default-name': 'ether3',
            'auto-negotiation': 'false',
            'speed': '10G-baseT',
            'disabled': 'false',
            'comment': 'NAS eth1',
        },
        {
            '.id': '*4',
            'name': 'ether4',
            'default-name': 'ether4',
            'auto-negotiation': 'true',
            'disabled': 'false',
        },
        {
            '.id': '*5',
            'name': 'ether5',
            'default-name': 'ether5',
            'auto-negotiation': 'true',
            'disabled': 'false',
            'comment': 'management',
        },
    ],
    'interface/ethernet/monitor': [
        {
            'name': 'ether1',
            'status': 'link-ok',
            'auto-negotiation': 'done',
            'rate': '10Gbps',
            'full-duplex': 'true',
        },
        {
            'name': 'ether2',
            'status': 'link-ok',
            'auto-negotiation': 'done',
            'rate': '10Gbps',
            'full-duplex': 'true',
        },
        {
            'name': 'ether3',
            'status': 'link-ok',
            'auto-negotiation': 'done',
            'rate': '5Gbps',
            'full-duplex': 'true',
        },
        {'name': 'ether4', 'status': 'no-link', 'auto-negotiation': 'incomplete'},
        {
            'name': 'ether5',
            'status': 'link-ok',
            'auto-negotiation': 'done',
            'rate': '1Gbps',
            'full-duplex': 'true',
        },
    ],
    'interface/bridge': [
        {
            '.id': '*1',
            'name': 'bridge',
            'mac-address': CRS_MAC,
            'protocol-mode': 'rstp',
            'vlan-filtering': 'true',
            'pvid': '1',
            'priority': '0x8000',
            'running': 'true',
            'disabled': 'false',
        },
    ],
    'interface/bridge/port': [
        {
            '.id': '*1',
            'interface': 'ether1',
            'bridge': 'bridge',
            'pvid': '1',
            'frame-types': 'admit-all',
            'hw': 'true',
            'status': 'in-bridge',
            'role': 'root-port',
            'edge-port': 'false',
            'forwarding': 'true',
            'disabled': 'false',
        },
        {
            '.id': '*2',
            'interface': 'ether2',
            'bridge': 'bridge',
            'pvid': '1',
            'frame-types': 'admit-only-untagged-and-priority-tagged',
            'hw': 'true',
            'status': 'in-bridge',
            'role': 'designated-port',
            'edge-port': 'true',
            'forwarding': 'true',
            'disabled': 'false',
        },
        {
            '.id': '*3',
            'interface': 'ether3',
            'bridge': 'bridge',
            'pvid': '255',
            'frame-types': 'admit-only-untagged-and-priority-tagged',
            'hw': 'true',
            'status': 'in-bridge',
            'role': 'designated-port',
            'edge-port': 'true',
            'forwarding': 'true',
            'disabled': 'false',
        },
        {
            '.id': '*4',
            'interface': 'ether4',
            'bridge': 'bridge',
            'pvid': '1',
            'frame-types': 'admit-all',
            'hw': 'true',
            'status': 'inactive',
            'role': 'disabled-port',
            'forwarding': 'false',
            'disabled': 'false',
        },
    ],
    'interface/bridge/vlan': [
        {
            '.id': '*1',
            'bridge': 'bridge',
            'vlan-ids': '255',
            'tagged': 'ether1,ether4,bridge',
            'untagged': 'ether3',
            'current-tagged': 'ether1,bridge',
            'current-untagged': 'ether3',
            'dynamic': 'false',
        },
        {
            '.id': '*2',
            'bridge': 'bridge',
            'vlan-ids': '1',
            'tagged': '',
            'untagged': '',
            'current-tagged': '',
            'current-untagged': 'ether1,ether2,ether4,bridge',
            'dynamic': 'true',
        },
    ],
    'interface/bridge/host': [
        {
            '.id': '*1',
            'mac-address': UPLINK_PEER,
            'vid': '1',
            'on-interface': 'ether1',
            'bridge': 'bridge',
            'age': '1s',
            'local': 'false',
            'external': 'true',
            'dynamic': 'true',
        },
        {
            '.id': '*2',
            'mac-address': NAS_NIC_A,
            'vid': '1',
            'on-interface': 'ether2',
            'bridge': 'bridge',
            'age': '4s',
            'local': 'false',
            'external': 'true',
            'dynamic': 'true',
        },
        {
            '.id': '*3',
            'mac-address': NAS_NIC_B,
            'vid': '255',
            'on-interface': 'ether3',
            'bridge': 'bridge',
            'age': '2s',
            'local': 'false',
            'external': 'true',
            'dynamic': 'true',
        },
        {
            '.id': '*4',
            'mac-address': CRS_MAC,
            'vid': '1',
            'on-interface': 'bridge',
            'bridge': 'bridge',
            'local': 'true',
            'external': 'false',
            'dynamic': 'false',
        },
    ],
    'ip/neighbor': [
        {
            '.id': '*1',
            'interface': 'ether1',
            'mac-address': UPLINK_PEER,
            'identity': 'Flex XG A',
            'platform': 'Ubiquiti Networks Inc.',
            'interface-name': 'te4',
            'system-caps': 'bridge',
            'system-caps-enabled': 'bridge',
            'address': '192.0.2.10',
            'discovered-by': 'lldp',
        },
        {
            '.id': '*2',
            'interface': 'ether5',
            'mac-address': MGMT_PEER,
            'identity': 'PoE Switch B',
            'platform': 'Ubiquiti Networks Inc.',
            'interface-name': 'Port 5',
            'address': '192.0.2.11',
            'discovered-by': 'lldp',
        },
    ],
    'ip/address': [
        {
            '.id': '*1',
            'address': '192.0.2.252/24',
            'network': '192.0.2.0',
            'interface': 'ether5',
            'actual-interface': 'ether5',
            'dynamic': 'false',
        },
    ],
    'interface/vlan': [],
}


class FakeRouterOS(requests.adapters.BaseAdapter):
    """The REST API of one fake device, answering a ``requests.Session`` in-process."""

    def __init__(self, tables: dict[str, Any] | None = None, *, unreachable: bool = False) -> None:
        super().__init__()
        self.tables = TABLES if tables is None else tables
        self.unreachable = unreachable
        self.requests: list[tuple[str, str]] = []
        self._expected_auth = 'Basic ' + base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()

    def send(  # noqa: D102 - the requests adapter contract
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        method = str(request.method)
        path = urlsplit(str(request.url)).path
        self.requests.append((method, path))
        if self.unreachable:
            raise requests.exceptions.ConnectionError(f'fake device unreachable: {request.url}')
        if request.headers.get('Authorization') != self._expected_auth:
            return self._json(request, 401, {'error': 401, 'message': 'Unauthorized'})
        key = path[len('/rest/') :] if path.startswith('/rest/') else path.lstrip('/')
        if method == 'GET':
            if key in self.tables:
                return self._json(request, 200, self.tables[key])
            return self._json(request, 404, {'error': 404, 'message': 'Not Found', 'detail': key})
        if method == 'POST':
            body = json.loads(request.body or b'{}')
            if not key.endswith('/monitor') or str(body.get('once', '')).lower() != 'true':
                return self._json(
                    request,
                    400,
                    {'error': 400, 'message': 'Bad Request', 'detail': 'monitor only'},
                )
            rows = self.tables.get(key)
            if rows is None:
                return self._json(
                    request, 404, {'error': 404, 'message': 'Not Found', 'detail': key}
                )
            wanted = [n.strip() for n in str(body.get('numbers', '')).split(',') if n.strip()]
            return self._json(
                request,
                200,
                [r for r in rows if r.get('name') in wanted or r.get('.id') in wanted],
            )
        return self._json(request, 405, {'error': 405, 'message': 'Method Not Allowed'})

    def close(self) -> None:  # noqa: D102 - the requests adapter contract
        return None

    @staticmethod
    def _json(request: requests.PreparedRequest, status: int, body: Any) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        response.headers['Content-Type'] = 'application/json'
        response.url = str(request.url)
        response.request = request
        response.encoding = 'utf-8'
        return response


def fake_session(
    tables: dict[str, Any] | None = None, *, unreachable: bool = False
) -> tuple[requests.Session, list[tuple[str, str]]]:
    """Return a ``requests.Session`` whose every request is answered by the fake device."""
    adapter = FakeRouterOS(tables, unreachable=unreachable)
    session = requests.Session()
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session, adapter.requests


@contextmanager
def fake_routeros(
    tables: dict[str, Any] | None = None, *, unreachable: bool = False
) -> Iterator[tuple[requests.Session, list[tuple[str, str]]]]:
    """Yield ``(session, requests seen)`` for a fake device; close the session afterwards."""
    session, seen = fake_session(tables, unreachable=unreachable)
    try:
        yield session, seen
    finally:
        session.close()
