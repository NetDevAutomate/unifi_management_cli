"""Both controller clients build their base URL from ``Credentials.scheme`` (issue 110).

``Credentials.from_env`` keeps the ``UNIFI_URL`` scheme (``https`` for a bare ``UNIFI_HOST``
or a URL without one), and the async ``UniFiClient`` and the sync shared session build
``{scheme}://{host}:{port}`` from it. The sync client's old port-80 rule is gone: a bare
host on port 80 is HTTPS for both. No test reaches a network: the async client goes to an
``httpx.MockTransport`` (so ``block_network``, which refuses every httpx send, is applied
only to the sync tests); the sync client is a fake over a ``FakeSession``.
"""

from __future__ import annotations

import httpx
import os
import pytest
from tests.fixtures_unifi import FAKE_TOKEN, FakeSession, default_routes, fake_client
from typing import Any
from unifi_mapper import api_client
from unifi_mapper.core.utils.auth import Credentials
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.diagnostics import port_diagnostics_tools as tools
from unifi_mapper.mcp import config


HOST = '192.0.2.1'


@pytest.mark.parametrize(
    ('env', 'scheme', 'port'),
    [
        ({'UNIFI_HOST': HOST}, 'https', 443),
        ({'UNIFI_HOST': HOST, 'UNIFI_PORT': '80'}, 'https', 80),
        ({'UNIFI_URL': f'https://{HOST}'}, 'https', 443),
        ({'UNIFI_URL': f'https://{HOST}:8443'}, 'https', 8443),
        ({'UNIFI_URL': f'http://{HOST}'}, 'http', 80),
        ({'UNIFI_URL': f'http://{HOST}:80'}, 'http', 80),
        ({'UNIFI_URL': f'http://{HOST}:8080'}, 'http', 8080),
    ],
    ids=[
        'bare-host',
        'bare-host-port-80',
        'https',
        'https-8443',
        'http-default-port',
        'http-80',
        'http-8080',
    ],
)
def test_from_env_keeps_the_url_scheme(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], scheme: str, port: int
) -> None:
    monkeypatch.setattr(os, 'environ', {**env, 'UNIFI_CONSOLE_API_TOKEN': FAKE_TOKEN})
    creds = Credentials.from_env()
    assert (creds.scheme, creds.host, creds.port) == (scheme, HOST, port)


def test_scheme_defaults_to_https_and_accepts_nothing_else() -> None:
    assert Credentials(host=HOST, api_token=FAKE_TOKEN).scheme == 'https'
    with pytest.raises(ValueError):
        Credentials(host=HOST, api_token=FAKE_TOKEN, scheme='ftp')  # type: ignore[arg-type]


@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_apply_credentials_to_env_round_trips_the_scheme(
    monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    creds = Credentials(host=HOST, port=8080, api_token=FAKE_TOKEN, scheme=scheme)  # type: ignore[arg-type]
    env: dict[str, str] = {}
    config.apply_credentials_to_env(creds, env)
    monkeypatch.setattr(os, 'environ', env)
    assert Credentials.from_env() == creds


@pytest.mark.parametrize('scheme', ['http', 'https'])
async def test_async_client_base_url_follows_the_scheme(scheme: str) -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={'meta': {'rc': 'ok'}, 'data': []})

    creds = Credentials(host=HOST, port=8443, api_token=FAKE_TOKEN, scheme=scheme)  # type: ignore[arg-type]
    async with UniFiClient(creds, transport=httpx.MockTransport(handle)):
        pass
    assert seen, 'the client sent nothing'
    assert all(url.startswith(f'{scheme}://{HOST}:8443/') for url in seen), seen


@pytest.mark.usefixtures('block_network')
@pytest.mark.parametrize(
    ('url', 'base_url'),
    [
        (f'https://{HOST}', f'https://{HOST}:443'),
        (f'http://{HOST}:80', f'http://{HOST}:80'),
        (f'http://{HOST}:8080', f'http://{HOST}:8080'),
    ],
    ids=['https', 'http-80', 'http-8080'],
)
def test_sync_client_base_url_follows_the_scheme(
    monkeypatch: pytest.MonkeyPatch, url: str, base_url: str
) -> None:
    built: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> Any:
        built.append(kwargs)
        client = fake_client(FakeSession(default_routes()))
        client.login = lambda: True  # type: ignore[method-assign]
        client.logout = lambda: True  # type: ignore[method-assign]
        return client

    monkeypatch.setenv('UNIFI_URL', url)
    monkeypatch.setenv('UNIFI_CONSOLE_API_TOKEN', FAKE_TOKEN)
    monkeypatch.setattr(api_client, 'UnifiApiClient', factory)
    tools._SHARED.reset()
    try:
        with tools._readonly_sync_client():
            pass
    finally:
        tools._SHARED.reset()
    assert [b['base_url'] for b in built] == [base_url]


@pytest.mark.usefixtures('block_network')
def test_sync_client_bare_host_on_port_80_is_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old sync-only rule (port 80 means http) is gone: a scheme comes only from UNIFI_URL."""
    built: list[dict[str, Any]] = []

    def factory(**kwargs: Any) -> Any:
        built.append(kwargs)
        client = fake_client(FakeSession(default_routes()))
        client.login = lambda: True  # type: ignore[method-assign]
        client.logout = lambda: True  # type: ignore[method-assign]
        return client

    monkeypatch.delenv('UNIFI_URL', raising=False)
    monkeypatch.setenv('UNIFI_HOST', HOST)
    monkeypatch.setenv('UNIFI_PORT', '80')
    monkeypatch.setenv('UNIFI_CONSOLE_API_TOKEN', FAKE_TOKEN)
    monkeypatch.setattr(api_client, 'UnifiApiClient', factory)
    tools._SHARED.reset()
    try:
        with tools._readonly_sync_client():
            pass
    finally:
        tools._SHARED.reset()
    assert [b['base_url'] for b in built] == [f'https://{HOST}:80']
