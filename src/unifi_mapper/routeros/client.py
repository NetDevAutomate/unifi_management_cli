"""A read-only RouterOS REST client.

RouterOS maps its command tree onto REST: ``GET /rest/interface/bridge/port`` is
``/interface/bridge/port print``, and ``POST /rest/interface/ethernet/monitor`` with
``{"numbers": "ether1", "once": "true"}`` is ``/interface/ethernet monitor ether1 once``.
Everything that changes state is a ``PUT``, ``PATCH``, ``DELETE`` or a ``POST`` to a
command such as ``/add``, ``/set`` or ``/remove``.

:class:`RouterOSClient` therefore allows exactly two shapes: ``GET`` of any path, and
``POST`` of a path ending in ``/monitor`` whose body carries ``once``. Any other method or
path raises :class:`~unifi_mapper.core.utils.readonly.ReadOnlyViolation` **before** a
socket is opened; the MCP runner reports that as ``READ_ONLY_VIOLATION`` and the CLI as a
bug. ``request_audit`` lists every request actually sent, as proof.

Failures become :class:`RouterOSError` carrying one of the repository's
:class:`~unifi_mapper.core.utils.errors.ErrorCodes`, so the MCP wrapper and the CLI map
them the same way as controller failures.
"""

from __future__ import annotations

import requests
from typing import Any, Optional
from unifi_mapper.core.utils.errors import ErrorCodes
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.core.utils.redact import redact_text
from unifi_mapper.routeros.config import RouterOSConfig


REST_PREFIX = '/rest'
MONITOR_SUFFIX = '/monitor'


class RouterOSError(Exception):
    """A RouterOS read failed. ``code`` is an ``ErrorCodes`` value; ``status`` the HTTP status."""

    def __init__(self, message: str, code: str, status: Optional[int] = None) -> None:
        """Build the error.

        Args:
            message: Redacted, human-readable description.
            code: An ``ErrorCodes`` value (``AUTHENTICATION_FAILED``, ``TIMEOUT``, ...).
            status: The HTTP status, when the device answered.
        """
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class RouterOSClient:
    """Read-only access to one RouterOS device's REST API.

    Use as a context manager so the HTTP session is closed::

        with RouterOSClient(RouterOSConfig.from_env()) as ros:
            rows = ros.get('interface/ethernet')
    """

    def __init__(self, config: RouterOSConfig, session: Optional[requests.Session] = None) -> None:
        """Prepare a session with Basic auth; nothing is sent until the first read.

        Args:
            config: Where the device is and how to authenticate.
            session: An existing ``requests.Session`` (tests inject a fake transport here).
        """
        self.config = config
        self.session = session or requests.Session()
        self.session.auth = (config.username, config.password.get_secret_value())
        self.session.verify = config.verify_ssl
        self.session.headers.update({'Accept': 'application/json'})
        if not config.verify_ssl:
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self.request_audit: list[str] = []

    def __enter__(self) -> RouterOSClient:
        """Return the client itself."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the HTTP session."""
        self.close()

    def close(self) -> None:
        """Close the HTTP session."""
        self.session.close()

    # --- the two allowed read shapes ---------------------------------------------------

    def get(self, path: str, params: Optional[dict[str, str]] = None) -> Any:
        """``GET /rest/<path>``: the ``print`` of a menu.

        Args:
            path: Menu path such as ``interface/ethernet`` (leading slash optional).
            params: Query parameters, e.g. ``{'.proplist': 'name,running'}`` or a field
                filter such as ``{'name': 'ether1'}``.

        Returns:
            The parsed JSON (a list of string-valued dicts for a menu).

        Raises:
            RouterOSError: The device refused, failed or could not be reached.
        """
        return self._request('GET', self._rest_path(path), params=params)

    def monitor(self, path: str, numbers: str) -> list[dict[str, Any]]:
        """``POST /rest/<path>/monitor`` with ``once``: a one-shot read of live state.

        ``monitor`` reads counters and negotiation results that ``print`` does not show
        (the negotiated ``rate`` of an ethernet port, for one). With ``once`` it returns
        a single sample and changes nothing.

        Args:
            path: Menu path such as ``interface/ethernet``.
            numbers: Comma-separated item names or ``.id`` values to monitor.

        Returns:
            One dict per monitored item.

        Raises:
            RouterOSError: The device refused, failed or could not be reached.
        """
        target = self._rest_path(path.rstrip('/') + MONITOR_SUFFIX)
        data = self._request('POST', target, json_body={'numbers': numbers, 'once': 'true'})
        if isinstance(data, dict):
            return [data]
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    # --- internals ---------------------------------------------------------------------

    @staticmethod
    def _rest_path(path: str) -> str:
        cleaned = '/' + path.strip().strip('/')
        return cleaned if cleaned.startswith(REST_PREFIX + '/') else REST_PREFIX + cleaned

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> Any:
        assert_read_only(method, path, json_body)
        url = f'{self.config.base_url}{path}'
        self.request_audit.append(f'{method} {path}')
        try:
            response = self.session.request(
                method, url, params=params, json=json_body, timeout=self.config.timeout
            )
        except requests.exceptions.Timeout as e:
            raise RouterOSError(
                f'RouterOS at {self.config.host} did not answer within {self.config.timeout}s: '
                f'{redact_text(e)}',
                ErrorCodes.TIMEOUT,
            ) from e
        except requests.exceptions.RequestException as e:
            raise RouterOSError(
                f'Could not reach RouterOS at {self.config.host}: {redact_text(e)}',
                ErrorCodes.CONTROLLER_UNREACHABLE,
            ) from e
        return self._parse(method, path, response)

    def _parse(self, method: str, path: str, response: requests.Response) -> Any:
        status = response.status_code
        if status in (401, 403):
            raise RouterOSError(
                f'RouterOS at {self.config.host} refused the credentials for '
                f'{self.config.username!r} (HTTP {status})',
                ErrorCodes.AUTHENTICATION_FAILED,
                status,
            )
        try:
            data = response.json()
        except ValueError as e:
            raise RouterOSError(
                f'RouterOS answered {method} {path} with HTTP {status} and a non-JSON body: '
                f'{redact_text(e)}',
                ErrorCodes.API_ERROR,
                status,
            ) from e
        if status >= 400:
            detail = ''
            if isinstance(data, dict):
                detail = str(data.get('detail') or data.get('message') or '')
            raise RouterOSError(
                f'RouterOS answered {method} {path} with HTTP {status}'
                + (f': {redact_text(detail)}' if detail else ''),
                ErrorCodes.API_ERROR,
                status,
            )
        return data


def assert_read_only(method: str, path: str, json_body: Optional[dict[str, Any]]) -> None:
    """Refuse anything but ``GET`` or a ``POST`` to ``.../monitor`` with ``once``.

    Args:
        method: HTTP method.
        path: Request path (``/rest/...``).
        json_body: The POST body, if any.

    Raises:
        ReadOnlyViolation: The request could change RouterOS state.
    """
    if method == 'GET':
        return
    if method == 'POST' and path.endswith(MONITOR_SUFFIX):
        if json_body is not None and str(json_body.get('once', '')).lower() == 'true':
            return
        raise ReadOnlyViolation(
            f'RouterOS monitor must be a one-shot read (once=true): refused POST {path}'
        )
    raise ReadOnlyViolation(
        f'RouterOS reads use GET, or POST to a /monitor command, only: refused {method} {path}'
    )
