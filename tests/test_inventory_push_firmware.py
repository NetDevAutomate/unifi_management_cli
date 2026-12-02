"""`inventory push-firmware`: upgrade one device from an image this host serves.

A USW Flex Mini accepted `inventory update-firmware`, entered upgrade mode and rebooted on
its old firmware every time, because its bootloader could not fetch the image from Ubiquiti's
CDN. Serving the same image from a host on its LAN and sending the controller's
``upgrade-external`` command upgraded it. These tests cover the steps of that
(``unifi_mapper.firmware_push``) and the command's preview/apply contract. The one-file
server runs on loopback; the controller and the CDN are faked, and nothing sleeps.
"""

from __future__ import annotations

import _socket
import hashlib
import pytest
import requests
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typer.testing import CliRunner
from unifi_mapper import firmware_push, inventory_cli
from unifi_mapper.firmware_push import FirmwareImage, FirmwarePushError, PushOutcome
from unifi_mapper.typer_cli import app


runner = CliRunner()
PAYLOAD = b'firmware-image-bytes' * 100
MD5 = hashlib.md5(PAYLOAD, usedforsecurity=False).hexdigest()
IMAGE = FirmwareImage(
    model='USMINI', version='2.1.6.762', url='https://cdn.example/USMINI.bin', md5=MD5
)
MINI = {
    'name': 'USW Flex Mini',
    'mac': '02:00:00:00:00:09',
    'model': 'USMINI',
    'type': 'switch',
    'version': '2.1.0.744',
    'upgradable': True,
    'upgrade_to_firmware': '2.1.6.762',
    'ip': '192.0.2.127',
    'state': 1,
    'adopted': True,
}


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: object = None, body: bytes = b'') -> None:
        self.status_code = status_code
        self._payload = payload
        self._body = body

    def json(self) -> object:
        return self._payload

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.posts: list[tuple[str, dict]] = []

    def post(self, url: str, json: dict, timeout: int) -> FakeResponse:
        self.posts.append((url, json))
        return self.response


class FakeClient:
    base_url = 'https://controller.example'
    is_unifi_os = True

    def __init__(self, response: FakeResponse | None = None) -> None:
        self.session = FakeSession(response or FakeResponse(payload={'meta': {'rc': 'ok'}}))
        self.logged_out = 0

    def logout(self) -> None:
        self.logged_out += 1


# ── find_firmware_image ────────────────────────────────────────────────────────


def _listing(*entries: dict) -> FakeClient:
    return FakeClient(FakeResponse(payload={'data': list(entries)}))


def test_the_image_is_the_listed_one_for_that_model_and_version() -> None:
    client = _listing(
        {'device': 'USMINI2', 'version': '2.1.6.762', 'url': 'https://x/other', 'md5sum': MD5},
        {'device': 'USMINI', 'version': '2.1.6.762', 'url': IMAGE.url, 'md5sum': MD5.upper()},
    )
    assert firmware_push.find_firmware_image(client, 'default', 'USMINI', '2.1.6.762') == IMAGE
    url, body = client.session.posts[0]
    assert url == 'https://controller.example/proxy/network/api/s/default/cmd/firmware'
    assert body == {'cmd': 'list-available'}


def test_an_unlisted_image_is_an_error() -> None:
    with pytest.raises(FirmwarePushError, match='no firmware image for USMINI 9.9.9'):
        firmware_push.find_firmware_image(_listing(), 'default', 'USMINI', '9.9.9')


@pytest.mark.parametrize(
    'entry',
    [
        {'url': 'ftp://cdn.example/x.bin', 'md5sum': MD5},
        {'url': IMAGE.url, 'md5sum': 'short'},
        {'url': IMAGE.url},
    ],
)
def test_a_listing_without_a_usable_url_and_md5_is_an_error(entry: dict) -> None:
    client = _listing({'device': 'USMINI', 'version': '2.1.6.762', **entry})
    with pytest.raises(FirmwarePushError, match='without a usable URL and MD5'):
        firmware_push.find_firmware_image(client, 'default', 'USMINI', '2.1.6.762')


# ── download_firmware ──────────────────────────────────────────────────────────


def _cdn(monkeypatch: pytest.MonkeyPatch, response: FakeResponse) -> list[str]:
    fetched: list[str] = []

    def fake_get(url: str, stream: bool, timeout: int) -> FakeResponse:
        fetched.append(url)
        return response

    monkeypatch.setattr(firmware_push.requests, 'get', fake_get)
    return fetched


def test_a_download_that_matches_its_md5_is_kept(monkeypatch, tmp_path: Path) -> None:
    fetched = _cdn(monkeypatch, FakeResponse(body=PAYLOAD))
    path = firmware_push.download_firmware(IMAGE, tmp_path)
    assert path.read_bytes() == PAYLOAD
    assert path.name == 'USMINI-2.1.6.762.bin'
    assert fetched == [IMAGE.url]


def test_a_download_that_fails_its_md5_is_removed(monkeypatch, tmp_path: Path) -> None:
    _cdn(monkeypatch, FakeResponse(body=PAYLOAD + b'tampered'))
    with pytest.raises(FirmwarePushError, match='fails its MD5 check'):
        firmware_push.download_firmware(IMAGE, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_refused_download_is_an_error(monkeypatch, tmp_path: Path) -> None:
    _cdn(monkeypatch, FakeResponse(status_code=403))
    with pytest.raises(FirmwarePushError, match='HTTP 403'):
        firmware_push.download_firmware(IMAGE, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_network_failure_is_an_error_without_the_url(monkeypatch, tmp_path: Path) -> None:
    def broken(url: str, stream: bool, timeout: int) -> FakeResponse:
        raise requests.ConnectionError(f'cannot reach {url}')

    monkeypatch.setattr(firmware_push.requests, 'get', broken)
    with pytest.raises(FirmwarePushError, match='download failed: ConnectionError$'):
        firmware_push.download_firmware(IMAGE, tmp_path)


# ── serve_firmware ─────────────────────────────────────────────────────────────


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a test connect to 127.0.0.1 and nowhere else.

    The suite's guard refuses every IPv4 connect so that no test reaches the controller; the
    one-file server is only worth testing through a real socket, and loopback cannot leave
    this host.
    """

    def connect(self: socket.socket, address: tuple[str, int]) -> None:
        if address[0] != '127.0.0.1':
            raise AssertionError(f'only loopback is allowed here, not {address[0]}')
        return _socket.socket.connect(self, address)

    monkeypatch.setattr(socket.socket, 'connect', connect)


def test_the_server_serves_that_one_file_and_records_who_fetched_it(
    tmp_path: Path, loopback: None
) -> None:
    path = tmp_path / 'USMINI-2.1.6.762.bin'
    path.write_bytes(PAYLOAD)
    (tmp_path / 'secret.txt').write_text('not served')

    with firmware_push.serve_firmware(path, '127.0.0.1') as server:
        assert server.url.endswith('/USMINI-2.1.6.762.bin')
        assert server.fetched_by == []
        with urllib.request.urlopen(server.url, timeout=5) as response:
            assert response.read() == PAYLOAD
        assert server.fetched_by == ['127.0.0.1']
        other = server.url.rsplit('/', 1)[0] + '/secret.txt'
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(other, timeout=5)
        assert refused.value.code == 404
        assert server.fetched_by == ['127.0.0.1']

    with pytest.raises(urllib.error.URLError):  # stopped once the block ends
        urllib.request.urlopen(server.url, timeout=2)


def test_a_device_without_an_ip_address_has_no_local_address() -> None:
    with pytest.raises(FirmwarePushError, match='no usable IP address'):
        firmware_push.local_address_for('N/A')


# ── trigger_external_upgrade ───────────────────────────────────────────────────


def test_the_trigger_sends_upgrade_external_with_the_url() -> None:
    client = FakeClient()
    assert firmware_push.trigger_external_upgrade(
        client, 'default', '02:00:00:00:00:AB', 'http://192.0.2.12:8000/image.bin'
    )
    url, body = client.session.posts[0]
    assert url == 'https://controller.example/proxy/network/api/s/default/cmd/devmgr'
    assert body == {
        'cmd': 'upgrade-external',
        'mac': '02:00:00:00:00:ab',
        'url': 'http://192.0.2.12:8000/image.bin',
    }


@pytest.mark.parametrize(
    'response',
    [FakeResponse(status_code=403), FakeResponse(payload={'meta': {'rc': 'error'}})],
)
def test_a_command_the_controller_does_not_accept_is_false(response: FakeResponse) -> None:
    assert not firmware_push.trigger_external_upgrade(FakeClient(response), 'default', 'm', 'u')


# ── wait_for_version ───────────────────────────────────────────────────────────


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A fake clock: ``time.sleep`` advances ``time.monotonic``; returns the sleeps asked for."""
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(firmware_push.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(firmware_push.time, 'sleep', sleep)
    return sleeps


def test_the_wait_ends_when_the_device_reports_the_target(clock: list[float]) -> None:
    versions = iter(['2.1.0.744', None, '2.1.6.762'])
    outcome = firmware_push.wait_for_version(lambda: next(versions), '2.1.6.762', 300, 5)
    assert outcome == PushOutcome(upgraded=True, version='2.1.6.762')
    assert clock == [5, 5]


def test_the_wait_times_out_with_the_last_version_seen(clock: list[float]) -> None:
    versions = iter(['2.1.0.744', None, None, None])
    outcome = firmware_push.wait_for_version(lambda: next(versions), '2.1.6.762', 15, 5)
    assert outcome == PushOutcome(upgraded=False, version='2.1.0.744')
    assert clock == [5, 5, 5]


# ── the command ────────────────────────────────────────────────────────────────


class Push:
    """What the faked seams saw, and the knobs a test turns."""

    def __init__(self) -> None:
        self.client = FakeClient()
        self.devices = [dict(MINI)]
        self.downloads = 0
        self.triggered: list[tuple[str, str]] = []
        self.accept = True
        self.outcome = PushOutcome(upgraded=True, version='2.1.6.762')
        self.fetched_by = ['192.0.2.127']
        self.served: list[tuple[str, int]] = []


@pytest.fixture
def push(monkeypatch: pytest.MonkeyPatch, block_network: None) -> Push:
    state = Push()
    monkeypatch.setattr(
        inventory_cli, 'get_api_client', lambda config_path=None: (state.client, 'default')
    )
    monkeypatch.setattr(
        inventory_cli, 'fetch_and_categorize_devices', lambda _c, _s: {'switch': state.devices}
    )
    monkeypatch.setattr(firmware_push, 'find_firmware_image', lambda _c, _s, _m, _v: IMAGE)
    monkeypatch.setattr(firmware_push, 'local_address_for', lambda _ip: '192.0.2.12')

    def fake_download(image: FirmwareImage, directory: Path) -> Path:
        state.downloads += 1
        path = directory / 'image.bin'
        path.write_bytes(PAYLOAD)
        return path

    class FakeServer:
        def __init__(self, bind_ip: str, port: int) -> None:
            self.url = f'http://{bind_ip}:{port or 49152}/image.bin'
            self.fetched_by = state.fetched_by

        def __enter__(self) -> FakeServer:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def fake_serve(path: Path, bind_ip: str, port: int = 0) -> FakeServer:
        state.served.append((bind_ip, port))
        return FakeServer(bind_ip, port)

    def fake_trigger(_client: object, _site: str, mac: str, url: str) -> bool:
        state.triggered.append((mac, url))
        return state.accept

    monkeypatch.setattr(firmware_push, 'download_firmware', fake_download)
    monkeypatch.setattr(firmware_push, 'serve_firmware', fake_serve)
    monkeypatch.setattr(firmware_push, 'trigger_external_upgrade', fake_trigger)
    monkeypatch.setattr(firmware_push, 'wait_for_version', lambda *_a, **_k: state.outcome)
    monkeypatch.delenv('UNIFI_CONFIG', raising=False)
    return state


def _run(*argv: str, device: str = 'USW Flex Mini', input: str | None = None):
    return runner.invoke(
        app, ['inventory', 'push-firmware', '--device', device, *argv], input=input
    )


def test_the_default_is_a_preview_that_downloads_and_writes_nothing(push: Push) -> None:
    result = _run()
    assert result.exit_code == 0, result.output
    assert push.downloads == 0 and push.triggered == [] and push.served == []
    assert '2.1.0.744' in result.output and '2.1.6.762' in result.output
    assert MD5 in result.output
    assert '--apply' in result.output
    assert push.client.logged_out == 1


def test_force_without_apply_still_previews(push: Push) -> None:
    result = _run('--force')
    assert result.exit_code == 0, result.output
    assert push.triggered == []
    assert 'no effect' in result.output


def test_apply_asks_and_a_no_pushes_nothing(push: Push) -> None:
    result = _run('--apply', input='n\n')
    assert result.exit_code == 0, result.output
    assert push.downloads == 0 and push.triggered == []
    assert 'cancelled' in result.output


def test_apply_with_force_serves_the_image_and_triggers_the_upgrade(push: Push) -> None:
    result = _run('--apply', '--force')
    assert result.exit_code == 0, result.output
    assert push.downloads == 1
    assert push.served == [('192.0.2.12', 0)]
    assert push.triggered == [('02:00:00:00:00:09', 'http://192.0.2.12:49152/image.bin')]
    assert 'now runs 2.1.6.762' in result.output
    assert push.client.logged_out == 1


def test_the_device_is_found_by_mac_and_bind_and_port_are_honoured(push: Push) -> None:
    result = _run(
        '--apply', '--force', '--bind', '192.0.2.50', '--port', '8000', device='02:00:00:00:00:09'
    )
    assert result.exit_code == 0, result.output
    assert push.served == [('192.0.2.50', 8000)]
    assert push.triggered[0][1] == 'http://192.0.2.50:8000/image.bin'


def test_an_unknown_device_exits_1(push: Push) -> None:
    result = _run(device='no-such-switch')
    assert result.exit_code == 1
    assert 'No single device' in result.output


def test_two_devices_with_one_name_exit_1(push: Push) -> None:
    push.devices.append({**MINI, 'mac': '02:00:00:00:00:0a'})
    result = _run('--apply', '--force')
    assert result.exit_code == 1
    assert push.triggered == []


def test_a_device_with_no_update_is_not_pushed(push: Push) -> None:
    push.devices[0].update(upgradable=False, upgrade_to_firmware='')
    result = _run('--apply', '--force')
    assert result.exit_code == 0, result.output
    assert push.triggered == []
    assert 'no firmware update available' in result.output


def test_a_command_the_controller_rejects_exits_1(push: Push) -> None:
    push.accept = False
    result = _run('--apply', '--force')
    assert result.exit_code == 1
    assert 'did not accept' in result.output


def test_a_device_that_never_fetched_the_image_exits_1_and_says_so(push: Push) -> None:
    push.outcome = PushOutcome(upgraded=False, version='2.1.0.744')
    push.fetched_by.clear()
    result = _run('--apply', '--force')
    assert result.exit_code == 1
    assert 'never fetched the image' in result.output


def test_a_device_that_fetched_but_did_not_upgrade_exits_1_and_says_so(push: Push) -> None:
    push.outcome = PushOutcome(upgraded=False, version='2.1.0.744')
    result = _run('--apply', '--force')
    assert result.exit_code == 1
    assert 'fetched the image but still reports' in result.output
