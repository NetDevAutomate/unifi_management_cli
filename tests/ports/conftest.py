"""A small site for the port-change tests: one switch, two profiles, three networks."""

from __future__ import annotations

import copy
import httpx
import json
import pytest
from pathlib import Path
from tests.fake_controller import API, FakeController, legacy
from typing import Any
from unifi_mapper.ports.held import HeldPorts
from unifi_mapper.ports.plan import PortPlanStore


SWITCH_MAC = '02:00:00:00:00:0a'
SWITCH_ID = 'dev-office-desk'
HOME = 'net-home'
MGMT = 'net-mgmt'
CCTV = 'net-cctv'
ACCESS_HOME = 'prof-access-home'
TRUNK_ALL = 'prof-trunk-all'

NETWORKS = [
    {'_id': HOME, 'name': 'Home LAN', 'purpose': 'corporate', 'vlan_enabled': False},
    {'_id': MGMT, 'name': 'Management', 'purpose': 'corporate', 'vlan_enabled': True, 'vlan': 255},
    {'_id': CCTV, 'name': 'CCTV', 'purpose': 'corporate', 'vlan_enabled': True, 'vlan': 10},
]

PROFILES = [
    {
        '_id': ACCESS_HOME,
        'name': 'Access Port VLAN 1 Home Auto',
        'forward': 'native',
        'native_networkconf_id': HOME,
        'tagged_vlan_mgmt': 'block_all',
        'autoneg': True,
        'poe_mode': 'auto',
    },
    {
        '_id': TRUNK_ALL,
        'name': 'Trunk VLAN 1 Home 2.5 Gbps',
        'forward': 'all',
        'native_networkconf_id': HOME,
        'tagged_vlan_mgmt': 'auto',
        'autoneg': False,
        'speed': 2500,
        'poe_mode': 'auto',
    },
]

OVERRIDES = [
    {'port_idx': 1, 'setting_preference': 'manual', 'name': 'Port 1', 'portconf_id': TRUNK_ALL},
    {'port_idx': 4, 'setting_preference': 'manual', 'name': 'Dock', 'portconf_id': ACCESS_HOME},
    {
        'port_idx': 5,
        'setting_preference': 'manual',
        'name': 'Uplink',
        'portconf_id': TRUNK_ALL,
        'speed': 10000,
    },
]


def make_device(overrides: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        '_id': SWITCH_ID,
        'mac': SWITCH_MAC,
        'name': 'Desk Switch 5-port',
        'type': 'usw',
        'model': 'USWED35',
        'ip': '192.0.2.182',
        'cfgversion': 'abc123',
        'port_table': [{'port_idx': i, 'name': f'Port {i}'} for i in range(1, 6)],
        'port_overrides': copy.deepcopy(OVERRIDES if overrides is None else overrides),
    }


class Site:
    """Mutable controller state the fake routes read from and write to."""

    def __init__(self) -> None:
        self.device = make_device()
        self.profiles = copy.deepcopy(PROFILES)
        self.networks = copy.deepcopy(NETWORKS)
        self.puts: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.next_profile_id = 'prof-new-1'
        # Failure knobs. A Response is returned instead of the real behaviour; an exception
        # is raised from the transport (a BaseException included), as a dropped connection or
        # an interrupt would.
        self.put_response: httpx.Response | None = None
        self.post_response: httpx.Response | None = None
        self.put_raises: BaseException | None = None
        self.post_raises: BaseException | None = None
        #: What ``GET stat/device`` does once a PUT has been sent (the re-read after a write).
        self.stat_device_after_put: httpx.Response | BaseException | None = None

    def routes(self) -> dict[str, Any]:
        return {
            f'{API}/stat/device': self._stat_device,
            f'{API}/rest/portconf': self._portconf,
            f'{API}/rest/networkconf': lambda req: legacy(self.networks),
            f'{API}/rest/device/{SWITCH_ID}': self._device_put,
        }

    def _stat_device(self, request: httpx.Request) -> Any:
        if self.puts and self.stat_device_after_put is not None:
            if isinstance(self.stat_device_after_put, BaseException):
                raise self.stat_device_after_put
            return self.stat_device_after_put
        return legacy([self.device])

    def _portconf(self, request: httpx.Request) -> dict[str, Any]:
        if request.method == 'POST':
            body = json.loads(request.content)
            self.posts.append(body)
            if self.post_raises is not None:
                raise self.post_raises
            if self.post_response is not None:
                return self.post_response
            created = {**body, '_id': self.next_profile_id}
            self.profiles.append(created)
            return legacy([created])
        return legacy(self.profiles)

    def _device_put(self, request: httpx.Request) -> Any:
        if request.method != 'PUT':
            return legacy([self.device])
        body = json.loads(request.content)
        self.puts.append(body)
        if self.put_raises is not None:
            raise self.put_raises
        if self.put_response is not None:
            return self.put_response
        self.device['port_overrides'] = copy.deepcopy(body['port_overrides'])
        return legacy([self.device])


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
def controller(site: Site) -> FakeController:
    return FakeController(site.routes())


@pytest.fixture
def store(tmp_path: Path) -> PortPlanStore:
    return PortPlanStore(tmp_path / 'plans')


@pytest.fixture
def no_held() -> HeldPorts:
    return HeldPorts(())


@pytest.fixture
def held_port_5() -> HeldPorts:
    return HeldPorts(((SWITCH_MAC.replace(':', ''), 5),))
