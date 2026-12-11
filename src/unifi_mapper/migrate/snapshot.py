"""Read-only capture of every controller object the migration reads or changes.

Owns :class:`Snapshot`, :func:`capture_snapshot` and :class:`SnapshotStore`. A capture is
GETs only, on a client the caller opens without explicit credentials, so under the CLI it
borrows the shared read-only guarded connection and a write is refused before it leaves the
host. It reads ``rest/networkconf``, ``rest/portconf``, ``rest/wlanconf``, ``rest/setting``,
``rest/user`` (fixed-IP entries kept), ``stat/device`` (trimmed to identity, state,
management network, uplink, ``port_overrides`` and the port table's VLAN and link keys),
``stat/sta`` (trimmed), ``stat/sysinfo`` (the version) and, when the controller serves them,
the v2 ``firewall-policies`` and ``firewall/zone`` lists. A read that fails is recorded as a
gap, never fatal, except ``rest/networkconf`` and ``stat/device``, without which nothing can
be planned.

Secrets are stripped with the repository's redactor (``strip_secrets``) before a snapshot is
returned; only the stripped paths are kept. Snapshots live under
``~/.local/state/unifi_management_cli/migrations/<migration id>/snapshot-<label>.json``
(``UNIFI_MIGRATION_DIR`` moves the ``migrations`` directory) and are never overwritten.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from pydantic import BaseModel, Field
from typing import Any, cast
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.core.utils.redact import strip_secrets


DEFAULT_MIGRATION_DIR = Path('~/.local/state/unifi_management_cli/migrations').expanduser()
#: Moves the migrations directory (a path; ``~`` expanded). Read when a store is built.
MIGRATION_DIR_ENV = 'UNIFI_MIGRATION_DIR'
DEFAULT_MIGRATION_ID = 'home-vlan-125'
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

DEVICE_KEYS = (
    '_id',
    'mac',
    'name',
    'model',
    'type',
    'state',
    'adopted',
    'ip',
    'version',
    'mgmt_network_id',
    'uplink',
    'lldp_table',
    'port_overrides',
    'port_table',
)
PORT_KEYS = (
    'port_idx',
    'name',
    'portconf_id',
    'forward',
    'native_networkconf_id',
    'tagged_networkconf_ids',
    'excluded_networkconf_ids',
    'tagged_vlan_mgmt',
    'voice_networkconf_id',
    'op_mode',
    'autoneg',
    'speed',
    'up',
    'is_uplink',
    'poe_mode',
    'poe_good',
    'last_connection',
)
CLIENT_KEYS = (
    'mac',
    'hostname',
    'name',
    'ip',
    'network',
    'network_id',
    'is_wired',
    'essid',
    'sw_mac',
    'sw_port',
    'vlan',
    'use_fixedip',
    'last_seen',
)
USER_KEYS = (
    '_id',
    'mac',
    'name',
    'hostname',
    'use_fixedip',
    'network_id',
    'fixed_ip',
    'virtual_network_override_enabled',
    'virtual_network_override_id',
)
ZONE_ENDPOINTS = ('firewall/zone', 'firewall/zones')


class Gap(BaseModel):
    """A read that did not succeed: what, and why (no secrets, no host)."""

    endpoint: str
    error: str


class Snapshot(BaseModel):
    """Every object the migration touches, as one controller served it at one moment."""

    version: int = 1
    migration_id: str = DEFAULT_MIGRATION_ID
    label: str
    captured_at: str
    site: str = 'default'
    controller_version: str | None = None
    networkconf: list[dict[str, Any]] = Field(default_factory=list)
    portconf: list[dict[str, Any]] = Field(default_factory=list)
    wlanconf: list[dict[str, Any]] = Field(default_factory=list)
    setting: list[dict[str, Any]] = Field(default_factory=list)
    user: list[dict[str, Any]] = Field(
        default_factory=list, description='fixed-IP and network-override entries only'
    )
    user_total: int | None = None
    device: list[dict[str, Any]] = Field(default_factory=list)
    sta: list[dict[str, Any]] = Field(default_factory=list)
    firewall_policies: list[dict[str, Any]] | None = None
    firewall_zones: list[dict[str, Any]] | None = None
    gaps: list[Gap] = Field(default_factory=list)
    stripped: list[str] = Field(default_factory=list)


def _dicts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and 'data' in value:
        value = cast(dict[str, Any], value)['data']
    if not isinstance(value, list):
        return []
    return [cast(dict[str, Any], v) for v in cast(list[Any], value) if isinstance(v, dict)]


def trim_device(device: dict[str, Any]) -> dict[str, Any]:
    """The device keys the migration reads; the port table keeps its VLAN and link keys."""
    trimmed = {k: device[k] for k in DEVICE_KEYS if k in device}
    if 'port_table' in trimmed:
        trimmed['port_table'] = [
            {k: p[k] for k in PORT_KEYS if k in p} for p in _dicts(trimmed['port_table'])
        ]
    return trimmed


def trim_client(client: dict[str, Any]) -> dict[str, Any]:
    """A client's identity, network and switch port."""
    return {k: client[k] for k in CLIENT_KEYS if k in client}


#: Key fragments a fixed-IP entry keeps beside :data:`USER_KEYS`: however a controller version
#: binds a reservation to a network, the snapshot records it.
USER_KEY_FRAGMENTS = ('network', 'fixed', 'vlan', 'local_dns')


def fixed_ip_users(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``rest/user`` entries that reserve an address or pin a network, trimmed."""
    return [
        {
            k: v
            for k, v in u.items()
            if k in USER_KEYS or any(fragment in k for fragment in USER_KEY_FRAGMENTS)
        }
        for u in users
        if u.get('use_fixedip') or u.get('virtual_network_override_enabled')
    ]


def _short(exc: BaseException) -> str:
    text = exc.message if isinstance(exc, ToolError) else f'{type(exc).__name__}: {exc}'
    return text.splitlines()[0][:200]


async def capture_snapshot(
    client: UniFiClient, *, migration_id: str = DEFAULT_MIGRATION_ID, label: str
) -> Snapshot:
    """Read the site through ``client`` (GETs only) and return a stripped snapshot.

    Raises:
        ToolError: ``rest/networkconf`` or ``stat/device`` could not be read.
    """
    gaps: list[Gap] = []

    async def read(endpoint: str, *, v2: bool = False, required: bool = False) -> Any:
        path = client.build_v2_path(endpoint) if v2 else client.build_path(endpoint)
        try:
            return await client.get(path)
        except Exception as exc:  # noqa: BLE001 - a gap is recorded; the required ones re-raise
            if required:
                raise
            gaps.append(Gap(endpoint=('v2 ' if v2 else '') + endpoint, error=_short(exc)))
            return None

    networks = _dicts(await read('rest/networkconf', required=True))
    devices = [trim_device(d) for d in _dicts(await read('stat/device', required=True))]
    profiles = _dicts(await read('rest/portconf'))
    wlans = _dicts(await read('rest/wlanconf'))
    settings = _dicts(await read('rest/setting'))
    users_raw = await read('rest/user')
    users = _dicts(users_raw)
    clients = [trim_client(c) for c in _dicts(await read('stat/sta'))]
    sysinfo = _dicts(await read('stat/sysinfo'))
    policies_raw = await read('firewall-policies', v2=True)
    zones_raw: Any = None
    for endpoint in ZONE_ENDPOINTS:
        zones_raw = await read(endpoint, v2=True)
        if zones_raw is not None:
            # The first that answers is the shape this controller serves; drop the other gap.
            gaps = [g for g in gaps if g.endpoint not in {f'v2 {e}' for e in ZONE_ENDPOINTS}]
            break

    raw = {
        'networkconf': networks,
        'portconf': profiles,
        'wlanconf': wlans,
        'setting': settings,
        'user': fixed_ip_users(users),
        'device': devices,
        'sta': clients,
        'firewall_policies': _dicts(policies_raw) if policies_raw is not None else None,
        'firewall_zones': _dicts(zones_raw) if zones_raw is not None else None,
    }
    clean, stripped = strip_secrets(raw)
    return Snapshot(
        migration_id=migration_id,
        label=label,
        captured_at=datetime.now(UTC).isoformat(timespec='milliseconds'),
        site=client.site_name,
        controller_version=str(sysinfo[0].get('version')) if sysinfo else None,
        user_total=len(users) if users_raw is not None else None,
        gaps=gaps,
        stripped=stripped,
        **cast(dict[str, Any], clean),
    )


def default_migration_dir() -> Path:
    """The migrations directory: ``UNIFI_MIGRATION_DIR`` when set and non-empty, else default."""
    raw = os.environ.get('UNIFI_MIGRATION_DIR', '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_MIGRATION_DIR


def check_name(value: str, what: str) -> str:
    """A migration id or label: letters, digits, ``.``, ``_``, ``-``; never a path.

    Raises:
        ValueError: anything else.
    """
    if not _NAME_RE.match(value):
        raise ValueError(f'not a {what}: {value!r} (letters, digits, . _ - only)')
    return value


class SnapshotStore:
    """Snapshots of one migration, one JSON file per label, never overwritten."""

    def __init__(self, migration_id: str = DEFAULT_MIGRATION_ID, base: Path | None = None):
        """Use ``base/<migration_id>``; ``base`` None reads ``UNIFI_MIGRATION_DIR``."""
        self.migration_id = check_name(migration_id, 'migration id')
        self.directory = (base if base is not None else default_migration_dir()) / migration_id

    def path(self, label: str) -> Path:
        """The file for ``label``."""
        return self.directory / f'snapshot-{check_name(label, "snapshot label")}.json'

    def save(self, snapshot: Snapshot) -> Path:
        """Write ``snapshot`` under its label.

        Raises:
            FileExistsError: a snapshot with that label exists (labels are never reused).
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path(snapshot.label)
        with path.open('x', encoding='utf-8') as fh:
            fh.write(snapshot.model_dump_json(indent=2))
        return path

    def load(self, label_or_path: str) -> Snapshot:
        """Read a snapshot by label, or by the path of a snapshot file.

        Raises:
            FileNotFoundError: no such snapshot.
        """
        candidate = Path(label_or_path).expanduser()
        if candidate.suffix == '.json' and candidate.is_file():
            path = candidate
        else:
            path = self.path(label_or_path)
        if not path.is_file():
            raise FileNotFoundError(path)
        return Snapshot.model_validate(json.loads(path.read_text(encoding='utf-8')))

    def labels(self) -> list[str]:
        """Every label, oldest capture first."""
        if not self.directory.is_dir():
            return []
        found: list[tuple[str, str]] = []
        for path in self.directory.glob('snapshot-*.json'):
            try:
                captured = json.loads(path.read_text(encoding='utf-8')).get('captured_at', '')
            except (OSError, ValueError):
                continue
            found.append((str(captured), path.stem.removeprefix('snapshot-')))
        return [label for _, label in sorted(found)]

    def latest(self) -> Snapshot:
        """The newest snapshot.

        Raises:
            FileNotFoundError: there is none yet.
        """
        labels = self.labels()
        if not labels:
            raise FileNotFoundError(self.directory / 'snapshot-*.json')
        return self.load(labels[-1])


def default_label(prefix: str = '') -> str:
    """A unique label from the clock: ``20261117T091500-1a2b`` (``prefix-`` first if given)."""
    stamp = f'{datetime.now(UTC).strftime("%Y%m%dT%H%M%S")}-{secrets.token_hex(2)}'
    return f'{prefix}-{stamp}' if prefix else stamp


#: What ``diff`` compares: each collection by ``_id`` (devices by their override arrays).
DIFF_COLLECTIONS = ('networkconf', 'portconf', 'wlanconf', 'setting', 'user', 'firewall_zones')


def diff_snapshots(a: Snapshot, b: Snapshot) -> list[dict[str, Any]]:
    """Every object added, removed or changed between two snapshots, field by field.

    Devices are compared on ``port_overrides`` only (the port table moves with traffic).

    Returns:
        ``{collection, id, name, change: added|removed|changed, fields: {key: [a, b]}}`` rows.
    """
    rows: list[dict[str, Any]] = []

    def compare(name: str, left: list[dict[str, Any]], right: list[dict[str, Any]]) -> None:
        old = {str(o.get('_id')): o for o in left}
        new = {str(o.get('_id')): o for o in right}
        for oid in sorted(set(old) | set(new)):
            before, after = old.get(oid), new.get(oid)
            label = str(
                (after or before or {}).get('name') or (after or before or {}).get('key') or oid
            )
            if before is None or after is None:
                rows.append(
                    {
                        'collection': name,
                        'id': oid,
                        'name': label,
                        'change': 'added' if before is None else 'removed',
                        'fields': {},
                    }
                )
                continue
            fields = {
                k: [before.get(k), after.get(k)]
                for k in sorted(set(before) | set(after))
                if before.get(k) != after.get(k)
            }
            if fields:
                rows.append(
                    {
                        'collection': name,
                        'id': oid,
                        'name': label,
                        'change': 'changed',
                        'fields': fields,
                    }
                )

    for name in DIFF_COLLECTIONS:
        compare(name, getattr(a, name) or [], getattr(b, name) or [])
    compare(
        'device',
        [{k: d.get(k) for k in ('_id', 'name', 'port_overrides')} for d in a.device],
        [{k: d.get(k) for k in ('_id', 'name', 'port_overrides')} for d in b.device],
    )
    return rows
