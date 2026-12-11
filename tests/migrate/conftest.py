"""The migration tests' site: the contract recordings (documentation values only).

``site()`` is the recorded controller as a :class:`Snapshot`; the ids below name the objects in
``tests/contract/fixtures/controller``. ``allow_loopback`` lets one test reach the localhost
stub while every other address stays refused (the root conftest blocks all sockets).
"""

from __future__ import annotations

import httpx
import pytest
import socket
from pathlib import Path
from tests.contract.controller_stub import load_fixtures
from typing import Any
from unifi_mapper.migrate.snapshot import Snapshot


SRC = '65a000000000000000000001'
MGMT = '65a000000000000000000002'
CCTV = '65a000000000000000000003'
IOT = '65a000000000000000000004'
ALL_PROFILE = '65b000000000000000000001'
TRUNK_HOME_AUTO = '65b000000000000000000005'
ACCESS_HOME_AUTO = '65b00000000000000000000d'
ACCESS_IOT = '65b000000000000000000010'
SWITCH_1 = '650000000000000000000d01'
SWITCH_2 = '650000000000000000000d02'
# Free documentation subnets beside the recordings' networks.
TEMP = '192.0.2.193/26'
PARKING = '198.51.100.193/26'

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_ASYNC_HANDLE = httpx.AsyncHTTPTransport.handle_async_request


def site(**overrides: Any) -> Snapshot:
    """The recordings as a snapshot; ``overrides`` replace whole collections."""
    loaded = load_fixtures()
    data: dict[str, Any] = {
        'migration_id': 'home-vlan-125',
        'label': 'test',
        'captured_at': '2026-11-17T09:00:00+00:00',
        'site': 'default',
        'controller_version': '9.5.21',
        'networkconf': loaded['networkconf'],
        'portconf': loaded['portconf'],
        'wlanconf': loaded['wlanconf'],
        'setting': loaded['setting'],
        'user': [u for u in loaded['user'] if u.get('use_fixedip')],
        'device': loaded['device'],
        'sta': loaded['sta'],
        'firewall_policies': loaded['firewall_policies'],
        'firewall_zones': loaded['firewall_zones'],
    }
    data.update(overrides)
    return Snapshot.model_validate(data)


@pytest.fixture(autouse=True)
def _migration_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Every migration file a test writes goes under its own directory."""
    path = tmp_path / 'migrations'
    monkeypatch.setenv('UNIFI_MIGRATION_DIR', str(path))
    return path


def _loopback(address: object) -> bool:
    host = address[0] if isinstance(address, tuple) and address else None
    return host in ('127.0.0.1', '::1')


@pytest.fixture
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let sockets reach 127.0.0.1 only (the localhost stub); everything else still fails."""

    def _connect(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _loopback(address):
            raise AssertionError(f'non-loopback connect in a migration test: {address!r}')
        return _REAL_CONNECT(self, address)  # type: ignore[arg-type]

    def _connect_ex(self: socket.socket, address: object) -> int:
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _loopback(address):
            raise AssertionError(f'non-loopback connect in a migration test: {address!r}')
        return _REAL_CONNECT_EX(self, address)  # type: ignore[arg-type]

    async def _handle(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host not in ('127.0.0.1', '::1'):
            raise AssertionError(f'non-loopback request in a migration test: {request.url}')
        return await _REAL_ASYNC_HANDLE(self, request)

    monkeypatch.setattr(socket.socket, 'connect', _connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', _connect_ex)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', _handle)
