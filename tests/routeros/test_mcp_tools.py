"""The MCP wrappers in ``mcp/tools/routeros.py`` against the in-process fake device.

The fake is a ``requests`` adapter; it reaches the wrapper through the ``_session`` seam
(as the network wrappers' tests replace ``_inner_transport``), so no socket is opened.
"""

from __future__ import annotations

import pytest
from tests.routeros.fake_routeros import (
    BASE_URL,
    NAS_NIC_A,
    PASSWORD,
    UPLINK_PEER,
    USER,
    fake_session,
)
from typing import Any
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.mcp.tools import routeros as routeros_tools
from unifi_mapper.mcp.tools.routeros import check_routeros_links, get_routeros_overview


def _env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = {
        'ROUTEROS_URL': BASE_URL,
        'ROUTEROS_USERNAME': USER,
        'ROUTEROS_PASSWORD': PASSWORD,
        'ROUTEROS_ALLOW_HTTP': 'true',  # the fake device answers on http://
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('ROUTEROS_TIMEOUT', raising=False)


def _fake_device(
    monkeypatch: pytest.MonkeyPatch,
    tables: dict[str, Any] | None = None,
    *,
    unreachable: bool = False,
) -> list[tuple[str, str]]:
    """Point the wrapper's session seam at a fake device; return the requests it will see."""
    session, seen = fake_session(tables, unreachable=unreachable)
    monkeypatch.setattr(routeros_tools, '_session', lambda: session)
    return seen


async def test_overview_returns_the_sanitised_report(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_device(monkeypatch)
    _env(monkeypatch)
    out = await get_routeros_overview()
    assert out['identity']['name'] == 'crs-test'
    assert out['bridges'][0]['protocol_mode'] == 'rstp'
    names = [i['name'] for i in out['interfaces']]
    assert names == ['ether1', 'ether2', 'ether3', 'ether4', 'ether5']
    assert out['interfaces'][0]['rate_mbps'] == 10000
    assert out['errors'] == [] and out['schema_version'] == 1
    assert 'GET /rest/interface/bridge/host' in out['request_audit']
    assert all(method in ('GET', 'POST') for method, _ in seen)
    assert out['transport_security'] == 'none'
    assert PASSWORD not in repr(out)


async def test_plain_http_without_the_opt_in_is_config_invalid_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_device(monkeypatch)
    _env(monkeypatch)
    monkeypatch.delenv('ROUTEROS_ALLOW_HTTP')
    with pytest.raises(ToolError) as info:
        await get_routeros_overview()
    assert seen == [], 'refused before any request carries the password'
    assert info.value.error_code == ErrorCodes.CONFIG_INVALID
    assert 'ROUTEROS_ALLOW_HTTP' in info.value.message
    assert info.value.suggestion and 'ROUTEROS_ALLOW_HTTP' in info.value.suggestion


async def test_check_links_reports_verdicts_and_echoes_the_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expectations = [
        {
            'interface': 'ether1',
            'description': 'uplink',
            'rate_mbps': 10000,
            'peer_mac': UPLINK_PEER,
        },
        {
            'interface': 'ether2',
            'description': 'NAS eth0',
            'pvid': 1,
            'hosts_include': [NAS_NIC_A],
        },
        {'interface': 'ether3', 'description': 'NAS eth1', 'rate_mbps': 10000},
    ]
    _fake_device(monkeypatch)
    _env(monkeypatch)
    out = await check_routeros_links(expectations, description='after re-cabling')
    assert out['passed'] is False
    assert out['summary'] == '2/3 link(s) passed; failing: ether3'
    assert out['description'] == 'after re-cabling'
    assert [v['passed'] for v in out['verdicts']] == [True, True, False]
    rate = next(c for c in out['verdicts'][2]['checks'] if c['check'] == 'rate_mbps')
    assert rate['observed'] == 5000 and rate['passed'] is False
    assert [link['name'] for link in out['links']] == ['ether1', 'ether2', 'ether3']
    assert out['identity']['model'] == 'CRS304-4XG-IN'


async def test_check_links_rejects_a_malformed_expectation_before_any_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_device(monkeypatch)
    _env(monkeypatch)
    with pytest.raises(ToolError) as info:
        await check_routeros_links([{'description': 'no interface'}])
    assert seen == []
    assert info.value.error_code == ErrorCodes.CONFIG_INVALID
    assert 'expectations[0]' in info.value.message


async def test_bad_credentials_map_to_authentication_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_device(monkeypatch)
    _env(monkeypatch, ROUTEROS_PASSWORD='not-the-right-value')  # pragma: allowlist secret
    with pytest.raises(ToolError) as info:
        await get_routeros_overview()
    assert info.value.error_code == ErrorCodes.AUTHENTICATION_FAILED
    assert 'not-the-right-value' not in info.value.message
    assert info.value.suggestion and '/ip/service' in info.value.suggestion


async def test_unreachable_device_maps_to_controller_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_device(monkeypatch, unreachable=True)
    _env(monkeypatch)
    with pytest.raises(ToolError) as info:
        await get_routeros_overview()
    assert info.value.error_code == ErrorCodes.CONTROLLER_UNREACHABLE
    assert info.value.suggestion and 'ROUTEROS_URL' in info.value.suggestion


async def test_a_bad_timeout_value_is_config_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_device(monkeypatch)
    _env(monkeypatch)
    monkeypatch.setenv('ROUTEROS_TIMEOUT', 'later')
    with pytest.raises(ToolError) as info:
        await get_routeros_overview()
    assert info.value.error_code == ErrorCodes.CONFIG_INVALID
    assert 'ROUTEROS_TIMEOUT' in info.value.message
