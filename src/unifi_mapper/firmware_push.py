"""Push a firmware image to a device from this host (`inventory push-firmware`).

A normal upgrade tells the device to fetch its image from Ubiquiti's CDN. Some devices cannot:
the USW Flex Mini's bootloader speaks plain HTTP/1.0, and when that fetch fails the device
reboots on its old firmware with nothing logged by the controller. The way round it is the
controller's custom upgrade (``cmd/devmgr`` ``upgrade-external``), which names any URL the
device can reach. This module does the four steps around that command:

1. ``find_firmware_image``: the URL and MD5 the controller publishes for a model and version
   (``cmd/firmware`` ``list-available``); no failed attempt is needed to learn them.
2. ``download_firmware``: fetch the image with a fresh HTTP session (the controller's
   credentials never go to the CDN) and verify the MD5 before anything is served.
3. ``serve_firmware``: serve that one file over HTTP on the address that faces the device,
   recording which clients fetched it.
4. ``trigger_external_upgrade`` and ``wait_for_version``: send the command, then poll until
   the device reports the new version or the timeout passes.
"""

from __future__ import annotations

import hashlib
import http.server
import ipaddress
import requests
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_CHUNK_BYTES = 64 * 1024
# The largest UniFi images are a few hundred MB; a body past this is not a firmware image.
MAX_FIRMWARE_BYTES = 1024 * 1024 * 1024
DEFAULT_WAIT_SECONDS = 300
DEFAULT_POLL_SECONDS = 5


class FirmwarePushError(Exception):
    """A step of the push failed; the message says which and why."""


@dataclass(frozen=True)
class FirmwareImage:
    """The image the controller publishes for one model and version."""

    model: str
    version: str
    url: str
    md5: str


@dataclass
class FirmwareServer:
    """A running one-file HTTP server: the URL to give the device and who fetched from it."""

    url: str
    fetched_by: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PushOutcome:
    """How the wait ended: the version the device last reported and whether it is the target."""

    upgraded: bool
    version: str


def _network_api(client: Any, site: str, path: str) -> str:
    prefix = '/proxy/network' if getattr(client, 'is_unifi_os', False) else ''
    return f'{client.base_url}{prefix}/api/s/{site}/{path}'


def find_firmware_image(client: Any, site: str, model: str, version: str) -> FirmwareImage:
    """Return the controller's published image for ``model`` at ``version``.

    Raises ``FirmwarePushError`` when the controller does not list that image, or lists it
    without a usable http(s) URL or MD5.
    """
    response = client.session.post(
        _network_api(client, site, 'cmd/firmware'), json={'cmd': 'list-available'}, timeout=30
    )
    if response.status_code != 200:
        raise FirmwarePushError(
            f'the controller refused the firmware list (HTTP {response.status_code})'
        )
    for entry in response.json().get('data', []):
        if entry.get('device') == model and entry.get('version') == version:
            url, md5 = str(entry.get('url') or ''), str(entry.get('md5sum') or '').lower()
            if urlsplit(url).scheme not in ('http', 'https') or len(md5) != 32:
                raise FirmwarePushError(
                    f'the controller lists {model} {version} without a usable URL and MD5'
                )
            return FirmwareImage(model=model, version=version, url=url, md5=md5)
    raise FirmwarePushError(f'the controller lists no firmware image for {model} {version}')


def download_firmware(image: FirmwareImage, directory: Path) -> Path:
    """Download ``image`` into ``directory`` and return its path once the MD5 matches.

    The file is removed again when the download is cut short, too large, or fails the check,
    so a path this returns is always the image the controller described.
    """
    target = directory / f'{image.model}-{image.version}.bin'
    digest = hashlib.md5(usedforsecurity=False)  # the controller publishes MD5, nothing stronger
    size = 0
    try:
        with requests.get(image.url, stream=True, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            if response.status_code != 200:
                raise FirmwarePushError(
                    f'the firmware download returned HTTP {response.status_code}'
                )
            with target.open('wb') as handle:
                for chunk in response.iter_content(DOWNLOAD_CHUNK_BYTES):
                    size += len(chunk)
                    if size > MAX_FIRMWARE_BYTES:
                        raise FirmwarePushError('the firmware download is larger than 1 GiB')
                    digest.update(chunk)
                    handle.write(chunk)
        if digest.hexdigest() != image.md5:
            raise FirmwarePushError(
                f'the downloaded image fails its MD5 check '
                f'(expected {image.md5}, got {digest.hexdigest()})'
            )
    except requests.RequestException as error:
        target.unlink(missing_ok=True)
        raise FirmwarePushError(f'the firmware download failed: {type(error).__name__}') from error
    except FirmwarePushError:
        target.unlink(missing_ok=True)
        raise
    return target


def local_address_for(device_ip: str) -> str:
    """The address of this host's interface that routes to ``device_ip``.

    A UDP socket is connected, which only asks the kernel for a route; nothing is sent.
    """
    try:
        ipaddress.ip_address(device_ip)
    except ValueError as error:
        raise FirmwarePushError(f'the device has no usable IP address ({device_ip!r})') from error
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((device_ip, 9))
        except OSError as error:
            raise FirmwarePushError(f'this host has no route to {device_ip}') from error
        return str(probe.getsockname()[0])


@contextmanager
def serve_firmware(path: Path, bind_ip: str, port: int = 0) -> Iterator[FirmwareServer]:
    """Serve the one file at ``path`` over HTTP on ``bind_ip`` for the length of the block.

    Only ``/<file name>`` answers; every other path is a 404, so nothing else on this host is
    exposed. ``port`` 0 lets the system pick a free one. The yielded ``FirmwareServer`` lists
    the address of each client that fetched the file.
    """
    payload = path.read_bytes()
    route = f'/{path.name}'
    fetched_by: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the name http.server dispatches on
            if self.path != route:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            fetched_by.append(self.client_address[0])

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            """Requests are recorded in ``fetched_by``; nothing is written to stderr."""

    try:
        server = http.server.ThreadingHTTPServer((bind_ip, port), Handler)
    except OSError as error:
        raise FirmwarePushError(
            f'cannot serve on {bind_ip}:{port or "any port"}: {error.strerror or error}'
        ) from error
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield FirmwareServer(
            url=f'http://{bind_ip}:{server.server_address[1]}{route}', fetched_by=fetched_by
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def trigger_external_upgrade(client: Any, site: str, mac: str, url: str) -> bool:
    """Tell the controller to upgrade the device from ``url``; True when it accepts."""
    try:
        response = client.session.post(
            _network_api(client, site, 'cmd/devmgr'),
            json={'cmd': 'upgrade-external', 'mac': mac.lower(), 'url': url},
            timeout=30,
        )
    except requests.RequestException:
        return False
    if response.status_code != 200:
        return False
    return bool(response.json().get('meta', {}).get('rc') == 'ok')


def wait_for_version(
    read_version: Callable[[], str | None],
    target: str,
    timeout: float = DEFAULT_WAIT_SECONDS,
    poll: float = DEFAULT_POLL_SECONDS,
) -> PushOutcome:
    """Poll ``read_version`` until it returns ``target`` or ``timeout`` seconds pass.

    ``read_version`` returns the device's reported version, or None while the controller
    cannot say (the device is rebooting, or the read failed).
    """
    deadline = time.monotonic() + timeout
    last = ''
    while True:
        version = read_version()
        if version:
            last = version
        if version == target:
            return PushOutcome(upgraded=True, version=target)
        if time.monotonic() >= deadline:
            return PushOutcome(upgraded=False, version=last)
        time.sleep(poll)
