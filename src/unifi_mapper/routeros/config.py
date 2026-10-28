"""RouterOS connection settings, read from ``ROUTEROS_*`` environment variables.

The MCP server loads these as their own credential family (``routeros`` in
``mcp/config.py``), atomically from the env file, exactly like ``UNIFI_NETWORK_*`` and
``PROTECT_*``. The CLI loads the same file through ``cli.load_env_from_config``. Either
way this module only ever reads the process environment.
"""

from __future__ import annotations

import os
from pydantic import BaseModel, Field, SecretStr
from typing import Literal
from urllib.parse import urlsplit


ENV_PREFIX = 'ROUTEROS_'
REQUIRED_KEYS = ('ROUTEROS_URL', 'ROUTEROS_USERNAME', 'ROUTEROS_PASSWORD')
DEFAULT_TIMEOUT = 10.0

TransportSecurity = Literal['verified', 'unverified', 'none']


class RouterOSConfig(BaseModel):
    """Where the RouterOS REST API is and how to authenticate to it.

    Attributes:
        base_url: ``https://host[:port]`` (no path). RouterOS serves REST under ``/rest``
            on the ``www-ssl`` service. Plain ``http://`` (the ``www`` service) sends the
            password in clear text on every request, so :meth:`from_env` accepts it only
            with ``ROUTEROS_ALLOW_HTTP=true``.
        username: RouterOS user. A ``read`` group user is enough for everything here.
        password: The user's password, never printed (``SecretStr``).
        verify_ssl: Verify the device's TLS certificate. Off by default because RouterOS
            ships a self-signed certificate; set ``ROUTEROS_VERIFY_SSL=true`` once a real
            one is installed.
        timeout: Per-request timeout in seconds.
    """

    base_url: str
    username: str
    password: SecretStr
    verify_ssl: bool = False
    timeout: float = Field(default=DEFAULT_TIMEOUT, gt=0)

    @property
    def transport_security(self) -> TransportSecurity:
        """Return how the credentials travel: ``verified``, ``unverified`` TLS, or ``none``.

        ``none`` is plain ``http://``: the basic-auth password crosses the network in
        clear text. ``unverified`` is TLS without certificate verification (RouterOS's
        default self-signed certificate): encrypted, but open to a machine in the path.
        """
        if urlsplit(self.base_url).scheme != 'https':
            return 'none'
        return 'verified' if self.verify_ssl else 'unverified'

    @property
    def host(self) -> str:
        """Return the bare host (no scheme, port or path) for messages and reports."""
        return urlsplit(self.base_url).hostname or self.base_url

    @classmethod
    def from_env(cls, prefix: str = ENV_PREFIX) -> RouterOSConfig:
        """Build the config from ``<prefix>URL``, ``<prefix>USERNAME`` and ``<prefix>PASSWORD``.

        ``<prefix>URL`` may be a URL, a bare host or ``host:port``; a bare host becomes
        ``https://host`` and any path is dropped. Optional: ``<prefix>VERIFY_SSL``
        (``true``/``false``, default false), ``<prefix>TIMEOUT`` (seconds, default 10) and
        ``<prefix>ALLOW_HTTP`` (``true``/``false``, default false), which an ``http://`` URL
        needs because it sends the password in clear text.

        Args:
            prefix: Environment variable prefix (default ``ROUTEROS_``).

        Returns:
            The populated config.

        Raises:
            ValueError: A required variable is missing or empty, ``TIMEOUT`` is not a
                positive number, or the URL is ``http://`` without ``ALLOW_HTTP=true``.
                The message names the variable, never a value.
        """
        url = os.environ.get(f'{prefix}URL')
        if not url:
            raise ValueError(f'{prefix}URL environment variable is required')
        username = os.environ.get(f'{prefix}USERNAME')
        if not username:
            raise ValueError(f'{prefix}USERNAME environment variable is required')
        password = os.environ.get(f'{prefix}PASSWORD')
        if not password:
            raise ValueError(f'{prefix}PASSWORD environment variable is required')
        raw_timeout = os.environ.get(f'{prefix}TIMEOUT', '') or str(DEFAULT_TIMEOUT)
        try:
            timeout = float(raw_timeout)
        except ValueError:
            raise ValueError(f'{prefix}TIMEOUT must be a number of seconds') from None
        if timeout <= 0:
            raise ValueError(f'{prefix}TIMEOUT must be greater than zero')
        base_url = normalise_base_url(url)
        if base_url.startswith('http://') and not _env_true(f'{prefix}ALLOW_HTTP'):
            raise ValueError(
                f'{prefix}URL is http://, which sends the password in clear text on every '
                f'request; use https:// (the www-ssl service) or set {prefix}ALLOW_HTTP=true'
            )
        return cls(
            base_url=base_url,
            username=username,
            password=SecretStr(password),
            verify_ssl=_env_true(f'{prefix}VERIFY_SSL'),
            timeout=timeout,
        )


def _env_true(name: str) -> bool:
    """Return whether ``name`` is set to ``true`` (any case); unset or anything else is false."""
    return (os.environ.get(name, '') or '').strip().lower() == 'true'


def normalise_base_url(value: str) -> str:
    """Return ``value`` as ``scheme://host[:port]`` with no path or trailing slash.

    A bare host or ``host:port`` gets ``https://``. A path (``/rest``) is dropped, because
    the client adds ``/rest`` itself.

    Args:
        value: A host, ``host:port`` or URL.

    Returns:
        The base URL.
    """
    text = value.strip()
    if not text.lower().startswith(('http://', 'https://')):
        text = f'https://{text}'
    parts = urlsplit(text)
    netloc = parts.netloc or parts.path.split('/')[0]
    return f'{parts.scheme.lower()}://{netloc}'
