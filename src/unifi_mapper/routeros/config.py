"""RouterOS connection settings, read from ``ROUTEROS_*`` environment variables.

The MCP server loads these as their own credential family (``routeros`` in
``mcp/config.py``), atomically from the env file, exactly like ``UNIFI_NETWORK_*`` and
``PROTECT_*``. The CLI loads the same file through ``cli.load_env_from_config``. Either
way this module only ever reads the process environment.
"""

from __future__ import annotations

import os
from pydantic import BaseModel, Field, SecretStr
from urllib.parse import urlsplit


ENV_PREFIX = 'ROUTEROS_'
REQUIRED_KEYS = ('ROUTEROS_URL', 'ROUTEROS_USERNAME', 'ROUTEROS_PASSWORD')
DEFAULT_TIMEOUT = 10.0


class RouterOSConfig(BaseModel):
    """Where the RouterOS REST API is and how to authenticate to it.

    Attributes:
        base_url: ``https://host[:port]`` (no path). RouterOS serves REST under ``/rest``
            on the ``www-ssl`` service; plain ``http://`` works when the ``www`` service
            is enabled, which is fine on a management VLAN.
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
    def host(self) -> str:
        """Return the bare host (no scheme, port or path) for messages and reports."""
        return urlsplit(self.base_url).hostname or self.base_url

    @classmethod
    def from_env(cls, prefix: str = ENV_PREFIX) -> RouterOSConfig:
        """Build the config from ``<prefix>URL``, ``<prefix>USERNAME`` and ``<prefix>PASSWORD``.

        ``<prefix>URL`` may be a URL, a bare host or ``host:port``; a bare host becomes
        ``https://host`` and any path is dropped. Optional: ``<prefix>VERIFY_SSL``
        (``true``/``false``, default false) and ``<prefix>TIMEOUT`` (seconds, default 10).

        Args:
            prefix: Environment variable prefix (default ``ROUTEROS_``).

        Returns:
            The populated config.

        Raises:
            ValueError: A required variable is missing or empty, or ``TIMEOUT`` is not a
                positive number. The message names the variable, never a value.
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
        return cls(
            base_url=normalise_base_url(url),
            username=username,
            password=SecretStr(password),
            verify_ssl=(os.environ.get(f'{prefix}VERIFY_SSL', 'false') or 'false').lower()
            == 'true',
            timeout=timeout,
        )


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
    return f'{parts.scheme}://{netloc}'
