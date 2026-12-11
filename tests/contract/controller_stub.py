"""A UniFi OS controller on localhost HTTPS, serving the recorded fixtures (issue 109).

``tests/fake_controller.py`` is an ``httpx.MockTransport``: it sits inside the process and
never sees the real ``mcp`` stdio stack, the sync ``requests`` session the port diagnostics
share, or the credential file the server resolves. This stub is a real socket, so a
``unifi-mcp`` **subprocess** can be pointed at it with nothing but an env file
(``UNIFI_URL=https://127.0.0.1:<port>``, a token, ``UNIFI_VERIFY_SSL=false``).

It answers what both controller clients send: ``GET /api/system`` (UniFi OS detection),
``GET .../self`` with ``X-API-KEY`` (token login), ``POST /api/auth/login`` (password login,
a ``TOKEN`` cookie), then the site routes under ``/proxy/network/api/s/<site>``. Every request
is recorded with its body, so a test asserts writes from the log, never from a return value.
Three knobs model the failures the apply path must survive: another port's override changes
between plan and apply (``mutate_port``, ``PLAN_STALE``), the PUT fails after the profile POST
succeeded (``fail_put``, an orphan profile), and the PUT returns 200 without applying
(``put_does_not_apply``, ``VERIFY_FAILED``).

The certificate is self-signed and generated per stub (``cryptography`` is already a
dependency through ``asyncssh``); clients run with verification off, as they do against a
console's own certificate.
"""

from __future__ import annotations

import copy
import datetime as dt
import ipaddress
import json
import re
import secrets
import ssl
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


FIXTURES = Path(__file__).parent / 'fixtures' / 'controller'
FIXTURE_FILES = ('device.json', 'networkconf.json', 'portconf.json', 'sta.json')
SITE = 'default'
API = f'/proxy/network/api/s/{SITE}'
LOGIN_PATHS = frozenset({'/api/system', f'{API}/self', '/api/auth/login', '/api/login'})
TOKEN = 'contract-stub-token-not-a-secret'  # pragma: allowlist secret
USERNAME = 'stub-admin'
PASSWORD = 'stub-password-not-a-secret'  # pragma: allowlist secret
# What the switch MAC, id and client MAC are in the recordings, for tests.
SWITCH_MAC = '02:00:00:00:00:0a'
SWITCH_ID = '650000000000000000000d01'
CLIENT_MAC = '02:00:00:00:00:0b'
UPLINK_PORT = 5
_DEVICE_ID = re.compile(rf'^{re.escape(API)}/(stat|rest)/device/([0-9a-f]{{24}})$')


def legacy(data: Any) -> dict[str, Any]:
    """Wrap ``data`` as the Network application does (``meta`` and ``data``)."""
    return {'meta': {'rc': 'ok'}, 'data': data}


def _error(msg: str) -> dict[str, Any]:
    return {'meta': {'rc': 'error', 'msg': msg}, 'data': []}


def load_fixtures(directory: Path = FIXTURES) -> dict[str, Any]:
    """Return the four recordings by endpoint name, deep-copied for mutation."""
    return {name[:-5]: json.loads((directory / name).read_text()) for name in FIXTURE_FILES}


@dataclass
class Recorded:
    """One request the stub answered."""

    method: str
    path: str
    body: Any = None
    status: int = 200


@dataclass
class ControllerState:
    """The site the stub serves and mutates; shared with the handler through the server."""

    devices: list[dict[str, Any]]
    networks: list[dict[str, Any]]
    profiles: list[dict[str, Any]]
    clients: list[dict[str, Any]]
    requests: list[Recorded] = field(default_factory=list)
    fail_put: bool = False
    put_does_not_apply: bool = False
    sessions: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    next_profile: int = 0x80

    def device(self, device_id: str) -> dict[str, Any] | None:
        for device in self.devices:
            if device.get('_id') == device_id or device.get('mac') == device_id:
                return device
        return None

    def create_profile(self, body: dict[str, Any]) -> dict[str, Any]:
        self.next_profile += 1
        created = {
            **body,
            '_id': f'65b0000000000000000000{self.next_profile:02x}',
            'site_id': '65c000000000000000000001',
        }
        self.profiles.append(created)
        return created


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server: _Server  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return None

    # -- plumbing ---------------------------------------------------------------------------

    def _body(self) -> Any:
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode('utf-8', 'replace')

    def _send(self, status: int, payload: Any, *, cookie: str | None = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        if cookie is not None:
            self.send_header('Set-Cookie', f'TOKEN={cookie}; Path=/; HttpOnly')
        self.end_headers()
        self.wfile.write(data)

    def _authenticated(self) -> bool:
        state = self.server.state
        if self.headers.get('X-API-KEY') == TOKEN:
            return True
        cookies = self.headers.get('Cookie') or ''
        for part in cookies.split(';'):
            name, _, value = part.strip().partition('=')
            if name == 'TOKEN' and value in state.sessions:
                return True
        return False

    def _handle(self, method: str) -> None:
        path = self.path.split('?', 1)[0]
        body = self._body()
        state = self.server.state
        with state.lock:
            status, payload, cookie = self._route(method, path, body, state)
            state.requests.append(Recorded(method, path, body, status))
        self._send(status, payload, cookie=cookie)

    def do_GET(self) -> None:  # noqa: N802 - stdlib names
        self._handle('GET')

    def do_POST(self) -> None:  # noqa: N802
        self._handle('POST')

    def do_PUT(self) -> None:  # noqa: N802
        self._handle('PUT')

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle('DELETE')

    # -- routes -----------------------------------------------------------------------------

    def _route(
        self, method: str, path: str, body: Any, state: ControllerState
    ) -> tuple[int, Any, str | None]:
        if method == 'GET' and path == '/api/system':
            return 200, {'name': 'stub-console', 'hardware': {'shortname': 'UDMPRO'}}, None
        if method == 'POST' and path == '/api/auth/login':
            creds = body if isinstance(body, dict) else {}
            if creds.get('username') == USERNAME and creds.get('password') == PASSWORD:
                cookie = secrets.token_hex(16)
                state.sessions.add(cookie)
                return 200, {'unique_id': 'stub', 'username': USERNAME}, cookie
            return 401, {'code': 'AUTHENTICATION_FAILED_INVALID_CREDENTIALS'}, None
        if not self._authenticated():
            return 401, _error('api.err.LoginRequired'), None
        if method == 'GET' and path == f'{API}/self':
            return 200, legacy([{'name': USERNAME, 'is_super': True}]), None
        if method == 'GET' and path == f'{API}/stat/device':
            return 200, legacy(state.devices), None
        if method == 'GET' and path == f'{API}/rest/networkconf':
            return 200, legacy(state.networks), None
        if method == 'GET' and path == f'{API}/stat/sta':
            return 200, legacy(state.clients), None
        if method == 'GET' and path in (f'{API}/rest/user', f'{API}/stat/alluser'):
            return 200, legacy([]), None
        if path == f'{API}/rest/portconf':
            if method == 'GET':
                return 200, legacy(state.profiles), None
            if method == 'POST' and isinstance(body, dict):
                return 200, legacy([state.create_profile(body)]), None
            return 400, _error('api.err.Invalid'), None
        match = _DEVICE_ID.match(path)
        if match:
            kind, device_id = match.groups()
            device = state.device(device_id)
            if device is None:
                return 400, _error('api.err.UnknownDevice'), None
            if method == 'GET':
                return 200, legacy([device]), None
            if method == 'PUT' and kind == 'rest':
                return self._put_device(device, body, state)
            return 400, _error('api.err.Invalid'), None
        return 404, _error('api.err.NotFound'), None

    @staticmethod
    def _put_device(
        device: dict[str, Any], body: Any, state: ControllerState
    ) -> tuple[int, Any, str | None]:
        if state.fail_put:
            return 400, _error('api.err.InvalidPayload'), None
        if not isinstance(body, dict) or not isinstance(body.get('port_overrides'), list):
            return 400, _error('api.err.InvalidPayload'), None
        if not state.put_does_not_apply:
            device['port_overrides'] = copy.deepcopy(body['port_overrides'])
            device['cfgversion'] = secrets.token_hex(8)
        return 200, legacy([device]), None


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, state: ControllerState, context: ssl.SSLContext) -> None:
        super().__init__(('127.0.0.1', 0), _Handler)
        self.state = state
        self.socket = context.wrap_socket(self.socket, server_side=True)


def self_signed_context(directory: Path) -> ssl.SSLContext:
    """Write a self-signed certificate for 127.0.0.1 under ``directory``; return its context."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'unifi-contract-stub')])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address('127.0.0.1'))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / 'stub.crt', directory / 'stub.key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


class ControllerStub:
    """The recorded site on a localhost HTTPS listener: start, point a client at ``url``, stop."""

    def __init__(self, fixtures: Path = FIXTURES) -> None:
        loaded = load_fixtures(fixtures)
        self.state = ControllerState(
            devices=loaded['device'],
            networks=loaded['networkconf'],
            profiles=loaded['portconf'],
            clients=loaded['sta'],
        )
        self._tmp = tempfile.TemporaryDirectory(prefix='unifi-stub-')
        self._server = _Server(self.state, self_signed_context(Path(self._tmp.name)))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # -- lifecycle --------------------------------------------------------------------------

    def start(self) -> ControllerStub:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._tmp.cleanup()

    def __enter__(self) -> ControllerStub:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f'https://{host}:{port}'

    def env_file_text(self) -> str:
        """The ``UNIFI_CONFIG`` file that points a ``unifi-mcp`` subprocess at this stub."""
        return (
            f'UNIFI_URL={self.url}\nUNIFI_API_TOKEN={TOKEN}\nUNIFI_SITE={SITE}\n'
            'UNIFI_VERIFY_SSL=false\nUNIFI_TIMEOUT=10\nUNIFI_MAX_RETRIES=1\n'
        )

    # -- what happened ----------------------------------------------------------------------

    @property
    def requests(self) -> list[Recorded]:
        with self.state.lock:
            return list(self.state.requests)

    @property
    def writes(self) -> list[tuple[str, str]]:
        """Every non-GET request after login, as ``(method, path)``."""
        return [
            (r.method, r.path)
            for r in self.requests
            if r.method != 'GET' and r.path not in LOGIN_PATHS
        ]

    @property
    def reads(self) -> list[tuple[str, str]]:
        """Every GET after login, as ``(method, path)``."""
        return [
            (r.method, r.path)
            for r in self.requests
            if r.method == 'GET' and r.path not in LOGIN_PATHS
        ]

    def clear(self) -> None:
        with self.state.lock:
            self.state.requests.clear()

    # -- knobs ------------------------------------------------------------------------------

    @property
    def device(self) -> dict[str, Any]:
        device = self.state.device(SWITCH_ID)
        assert device is not None
        return device

    def mutate_port(self, port_idx: int, **fields: Any) -> None:
        """Change another port's override out of band, so a plan's fingerprint goes stale."""
        with self.state.lock:
            overrides = self.device['port_overrides']
            for entry in overrides:
                if entry.get('port_idx') == port_idx:
                    entry.update(fields)
                    return
            overrides.append({'port_idx': port_idx, 'setting_preference': 'manual', **fields})

    def set_fail_put(self, value: bool = True) -> None:
        """Make ``PUT rest/device`` answer 400 (after any profile POST already succeeded)."""
        with self.state.lock:
            self.state.fail_put = value

    def set_put_does_not_apply(self, value: bool = True) -> None:
        """Make ``PUT rest/device`` answer 200 without changing the device."""
        with self.state.lock:
            self.state.put_does_not_apply = value
