"""Request controls for the AP audit's real guarded reader."""

import pytest
from tests.fixtures_unifi import FakeResponse
from types import SimpleNamespace
from unifi_mapper.diagnostic_reads import fetch


class RecordingSession:
    def __init__(self, status=200):
        self.status = status
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.status, {'data': []})

    def post(self, url, **kwargs):
        return self.get(url, **kwargs)


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_per_call_timeout_and_redirect_controls_do_not_mutate_client(method):
    session = RecordingSession()
    client = SimpleNamespace(base_url='https://192.0.2.1', timeout=30, session=session)
    result = fetch(client, '/read', method=method, timeout=3, allow_redirects=False)
    assert result.ok
    assert session.calls[0][1]['timeout'] == 3
    assert session.calls[0][1]['allow_redirects'] is False
    assert client.timeout == 30


def test_disabled_redirect_is_an_explicit_unusable_source():
    session = RecordingSession(302)
    client = SimpleNamespace(base_url='https://192.0.2.1', timeout=30, session=session)
    result = fetch(client, '/read', timeout=3, allow_redirects=False)
    assert not result.ok
    assert result.status == 302
    assert len(session.calls) == 1


def test_guarded_helper_uses_real_guard_and_query_post(monkeypatch):
    from contextlib import contextmanager
    from tests.fixtures_unifi import FakeSession, fake_client
    from unifi_mapper.core.utils.readonly import ReadOnlyViolation, install_read_only_guard
    from unifi_mapper.diagnostics import port_diagnostics_tools as tools

    session = FakeSession({('POST', r'/system-log/client-alert$'): {'data': []}})
    client = fake_client(session)
    install_read_only_guard(client)

    @contextmanager
    def connected():
        yield client, 'default'

    monkeypatch.setattr(tools, '_readonly_sync_client', connected)
    result = tools.read_controller_query(
        'v2', 'system-log/client-alert', method='POST', parameters={'pageNumber': 0}
    )
    assert result['ok']
    assert session.calls[-1]['json'] == {'pageNumber': 0}
    with pytest.raises(ReadOnlyViolation):
        tools.read_controller_query('legacy', 'rest/device', method='POST')
    with pytest.raises(ReadOnlyViolation):
        tools.read_controller_query('absolute', 'https://other.invalid/read')
    assert len(session.calls) == 1


async def test_reader_preserves_status_and_strips_payload(monkeypatch):
    from unifi_mapper.diagnostics import port_diagnostics_tools as tools
    from unifi_mapper.diagnostics.ap_room.evidence import ControllerQuery
    from unifi_mapper.diagnostics.ap_room.read_adapter import GuardedControllerReader

    def reply(*args, **kwargs):
        return {
            'site': 'default',
            'path': '/read',
            'ok': True,
            'http_status': 200,
            'data': [{'name': 'AP A', 'x_password': 'fixture-value'}],  # pragma: allowlist secret
            'error': None,
            'request_audit': [{'method': 'GET', 'path': '/read'}],
        }

    monkeypatch.setattr(tools, 'read_controller_query', reply)
    reader = GuardedControllerReader()
    page = await reader.read(
        ControllerQuery(source_id='devices', path='stat/device'), reader.clock.monotonic() + 10
    )
    assert page.http_status == 200
    assert 'x_password' not in page.payload['data'][0]
    assert any('x_password' in p for p in page.sanitised_paths)
