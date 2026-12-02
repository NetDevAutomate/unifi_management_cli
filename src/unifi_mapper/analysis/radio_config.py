"""Radio configuration management for UniFi APs.

Supports snapshot (backup), apply (optimise), and restore operations
so changes are always reversible.
"""

import json
import os
import re
import shlex
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence
from unifi_mapper.analysis.port_counter_baseline import state_dir
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError


# Snapshot files live under the XDG state directory (``state_dir()``, issue 010), never the
# working directory: under uvx the MCP server's CWD is whatever the client chose.
RADIO_SNAPSHOT_FILENAME = 'radio-snapshot.json'
RADIO_PRE_OPTIMIZATION_FILENAME = 'radio-pre-optimization.json'
RADIO_PRE_AUTOCHANNEL_FILENAME = 'radio-pre-autochannel.json'


def default_radio_snapshot_path(filename: str = RADIO_SNAPSHOT_FILENAME) -> Path:
    """Return ``state_dir() / filename`` (read at call time; nothing is created).

    Args:
        filename: The snapshot's file name; the plain ``radio snapshot`` default unless given.

    Returns:
        The absolute path under ``$XDG_STATE_HOME/unifi_mapper/``.
    """
    return state_dir() / filename


def restore_command(snapshot_path: str | Path) -> str:
    """Return the exact CLI command that previews a restore from ``snapshot_path``.

    The path is shell-quoted, so the command can be pasted as is; ``radio restore`` previews
    by default and needs ``--apply`` to write.
    """
    return f'unifi-mapper radio restore --snapshot {shlex.quote(str(snapshot_path))}'


CHANNEL_MOVES_VAR = 'UNIFI_RADIO_CHANNEL_MOVES'
_CHANNEL_MOVE = re.compile(r'^(?P<name>[^=]+?)\s*=\s*(?P<src>\d+)\s*>\s*(?P<dst>\d+)$')


@dataclass(frozen=True)
class ChannelMove:
    """A site rule for the 5 GHz plan.

    An AP whose name contains ``name_contains`` and whose 5 GHz radio sits on ``from_channel``
    is moved to ``to_channel`` when the plan touches that radio. The rules come from the site's own configuration (``UNIFI_RADIO_CHANNEL_MOVES``); the
    repository ships none, so ``radio optimize`` makes the same plan on any site.
    """

    name_contains: str
    from_channel: int
    to_channel: int


def channel_moves_from_env() -> list[ChannelMove]:
    """Parse ``UNIFI_RADIO_CHANNEL_MOVES``: comma-separated ``NAME=FROM>TO`` entries.

    ``Kitchen=36>44`` moves every AP whose name contains ``Kitchen`` off channel 36 to 44.
    Unset or blank means no moves. A malformed entry raises ``ValueError`` naming the
    variable and the grammar, so a typo fails the run instead of silently doing nothing.
    """
    raw = os.environ.get(CHANNEL_MOVES_VAR, '')
    moves: list[ChannelMove] = []
    for entry in (e.strip() for e in raw.split(',')):
        if not entry:
            continue
        m = _CHANNEL_MOVE.match(entry)
        if not m or not m.group('name').strip():
            raise ValueError(
                f'{CHANNEL_MOVES_VAR}: cannot read {entry!r}; '
                'each entry is NAME=FROM>TO, for example Kitchen=36>44'
            )
        moves.append(
            ChannelMove(m.group('name').strip(), int(m.group('src')), int(m.group('dst')))
        )
    return moves


async def snapshot_radio_config(output_path: str | Path | None = None) -> dict:
    """Snapshot current radio configuration for all APs.

    Returns dict and, when ``output_path`` is given, writes it there for a later restore
    (the callers' default is :func:`default_radio_snapshot_path`).
    """
    async with UniFiClient() as client:
        devices = await client.get_devices()

    snapshot = {
        'timestamp': datetime.now().isoformat(),
        'aps': [],
    }

    for d in devices:
        if d.get('type') != 'uap':
            continue
        snapshot['aps'].append(
            {
                'device_id': d['_id'],
                'name': d.get('name', 'Unknown'),
                'mac': d.get('mac', ''),
                'radio_table': d.get('radio_table', []),
            }
        )

    if output_path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, indent=2))

    return snapshot


RADIO_WRITE_FIELDS = (
    'channel',
    'ht',
    'tx_power_mode',
    'tx_power',
    'min_rssi_enabled',
    'min_rssi',
)


def _coerce_radio_value(field: str, value):
    """Match the type the controller stores for a radio field.

    Fixed channels are stored as `int` (`AP B na=60`, `AP C na=157`); only the
    sentinel `'auto'` is a string. Writing `'149'` is accepted by the API and then
    ignored — the silent-no-op failure mode this repo exists to detect.
    """
    if field == 'channel' and not (isinstance(value, str) and not str(value).isdigit()):
        return int(value)
    return value


def build_radio_table_updates(
    devices: list[dict],
    changes: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Merge radio changes into ONE payload per device.

    Previously each change was turned into its own PUT built from the same cached
    device dict, so two changes to one AP (`ng` width plus `na` channel) meant the
    second PUT carried the original radio_table and silently reverted the first.

    Args:
        devices: Devices as returned by `get_devices()`.
        changes: Change dicts with `device_id`, `radio` ('ng'/'na'/'6e') and any of
            RADIO_WRITE_FIELDS. A change may also carry `remove_fields`, an
            iterable of RADIO_WRITE_FIELDS names to DELETE from the radio rather
            than set. Removal is needed because the controller rejects a null
            value, so clearing a manual override (e.g. a `tx_power` pinning an
            AP low while `tx_power_mode` already reads 'auto') requires the key
            to be absent. Fields outside RADIO_WRITE_FIELDS are ignored, so a
            caller cannot delete `radio` or `mac` and corrupt the payload.

    Returns:
        (plans, missing) where each plan has `device_id`, `name`, `mac`, `radios`
        (the radio ids touched), `radio_table` and a ready-to-PUT `payload`.
        `missing` lists changes whose device_id was not found.
    """
    device_map = {d['_id']: d for d in devices if d.get('type') == 'uap'}

    grouped: dict[str, list[dict]] = {}
    missing: list[dict] = []
    for change in changes:
        device_id = change.get('device_id')
        if not isinstance(device_id, str) or device_id not in device_map:
            missing.append({'device_id': device_id, 'status': 'NOT_FOUND'})
            continue
        grouped.setdefault(device_id, []).append(change)

    plans: list[dict] = []
    for device_id, device_changes in grouped.items():
        device = device_map[device_id]
        patches: dict[str, dict] = {}
        removals: dict[str, set[str]] = {}
        for change in device_changes:
            target = change.get('radio')
            if not isinstance(target, str):
                continue
            patch = patches.setdefault(target, {})
            for field in RADIO_WRITE_FIELDS:
                if field in change:
                    patch[field] = _coerce_radio_value(field, change[field])
            drop = change.get('remove_fields') or ()
            if not isinstance(drop, str):
                removals.setdefault(target, set()).update(
                    field for field in drop if field in RADIO_WRITE_FIELDS
                )

        new_radio_table = []
        for radio in device.get('radio_table', []):
            radio_id = radio.get('radio') or radio.get('name')
            if radio_id in patches:
                updated = dict(radio)
                updated.update(patches[radio_id])
                for field in removals.get(radio_id, ()):
                    updated.pop(field, None)
                new_radio_table.append(updated)
            else:
                new_radio_table.append(radio)

        payload = {
            '_id': device_id,
            'mac': device['mac'],
            'radio_table': new_radio_table,
        }
        for field in ('config_version', 'cfgversion', 'config_revision'):
            if field in device:
                payload[field] = device[field]

        plans.append(
            {
                'device_id': device_id,
                'name': device.get('name', 'Unknown'),
                'mac': device['mac'],
                'radios': list(patches),
                'radio_table': new_radio_table,
                'payload': payload,
            }
        )

    return plans, missing


IOT_CHANNEL_LOCK_API_ERROR = 'api.err.RadioChannelLockedByIot'


def describe_apply_error(error: BaseException) -> str:
    """Turn a controller write failure into the status line the CLI prints.

    The controller answers a 2.4 GHz channel write with HTTP 400
    ``api.err.RadioChannelLockedByIot`` when any SSID has IoT Optimization ->
    "Lock 2.4 GHz to Channel 6 (All APs)" ticked. On 2026-10-29 seven APs failed that
    way with only the raw JSON to go on; name the cause and the fix instead.
    """
    text = str(error)
    if IOT_CHANNEL_LOCK_API_ERROR in text:
        return (
            'FAILED: channel locked by an SSID\'s IoT Optimization ("Lock 2.4 GHz to '
            f'Channel 6") - {IOT_CHANNEL_LOCK_API_ERROR}; untick it on that WLAN and re-run'
        )
    return f'FAILED: {text}'


async def apply_radio_config(
    changes: list[dict],
    dry_run: bool = True,
) -> list[dict]:
    """Apply radio configuration changes to APs, one atomic write per device.

    Args:
        changes: List of dicts with keys:
            - device_id: AP device ID
            - radio: 'ng' (2.4GHz), 'na' (5GHz) or '6e' (6GHz)
            - channel: int (0 or 'auto' = auto)
            - ht: str channel width ('20', '40', '80', '160')
            - tx_power_mode: 'auto', 'high', 'medium', 'low', 'custom'
            - tx_power: int dBm (when mode='custom')
            - min_rssi_enabled: bool (optional)
            - min_rssi: int (optional, negative dBm value)
        dry_run: If True, only report what would change

    Returns:
        List of result dicts, one per (device, radio) pair, for CLI compatibility.
    """
    async with UniFiClient() as client:
        devices = await client.get_devices()

    plans, missing = build_radio_table_updates(devices, changes)
    results: list[dict] = list(missing)

    if dry_run:
        for plan in plans:
            for radio_id in plan['radios']:
                results.append(
                    {
                        'device_id': plan['device_id'],
                        'name': plan['name'],
                        'radio': radio_id,
                        'status': 'DRY_RUN',
                    }
                )
        return results

    async with UniFiClient() as client:
        for plan in plans:
            try:
                path = client.build_path(f'rest/device/{plan["device_id"]}')
                await client.put(path, plan['payload'])
                await client.force_provision(plan['mac'])
                status = 'APPLIED'
            except Exception as e:
                status = describe_apply_error(e)
            for radio_id in plan['radios']:
                results.append(
                    {
                        'device_id': plan['device_id'],
                        'name': plan['name'],
                        'radio': radio_id,
                        'status': status,
                    }
                )

    return results


async def restore_radio_config(
    snapshot_path: str | Path | None = None, dry_run: bool = True
) -> list[dict]:
    """Restore radio configuration from a snapshot file.

    Args:
        snapshot_path: Path to snapshot JSON file; ``None`` means the XDG default
            (:func:`default_radio_snapshot_path`).
        dry_run: If True, only report what would change
    """
    path = Path(snapshot_path) if snapshot_path else default_radio_snapshot_path()
    if not path.exists():
        raise ToolError(
            message=f'Snapshot file not found: {path}',
            error_code=ErrorCodes.BACKUP_NOT_FOUND,
        )

    snapshot = json.loads(path.read_text())
    results = []

    async with UniFiClient() as client:
        devices = await client.get_devices()

    device_map = {d['_id']: d for d in devices if d.get('type') == 'uap'}

    async with UniFiClient() as client:
        for ap in snapshot['aps']:
            device_id = ap['device_id']
            device = device_map.get(device_id)
            if not device:
                results.append(
                    {
                        'device_id': device_id,
                        'name': ap['name'],
                        'status': 'NOT_FOUND',
                    }
                )
                continue

            if dry_run:
                results.append(
                    {
                        'device_id': device_id,
                        'name': ap['name'],
                        'status': 'DRY_RUN (would restore)',
                    }
                )
                continue

            payload = {
                '_id': device_id,
                'mac': device['mac'],
                'radio_table': ap['radio_table'],
            }
            for field in ('config_version', 'cfgversion', 'config_revision'):
                if field in device:
                    payload[field] = device[field]

            try:
                path_url = client.build_path(f'rest/device/{device_id}')
                await client.put(path_url, payload)
                await client.force_provision(device['mac'])
                results.append(
                    {
                        'device_id': device_id,
                        'name': ap['name'],
                        'status': 'RESTORED',
                    }
                )
            except Exception as e:
                results.append(
                    {
                        'device_id': device_id,
                        'name': ap['name'],
                        'status': f'FAILED: {e}',
                    }
                )

    return results


def build_optimisation_plan(
    devices: list[dict], channel_moves: Sequence[ChannelMove] = ()
) -> list[dict]:
    """Build recommended radio changes based on current state.

    Recommendations:
    - 5GHz: increase to 80MHz width
    - 2.4GHz: reduce tx_power to 12 dBm
    - 5GHz: apply the site's configured channel moves (``channel_moves``, from
      ``UNIFI_RADIO_CHANNEL_MOVES``); none by default
    - Enable min_rssi at -75 on all APs
    """
    changes = []

    for d in devices:
        if d.get('type') != 'uap':
            continue

        device_id = d['_id']
        name = d.get('name', 'Unknown')

        for radio in d.get('radio_table', []):
            radio_id = radio.get('radio') or radio.get('name')

            if radio_id == 'na':  # 5GHz
                current_ht = str(radio.get('ht', '20'))
                if int(current_ht) < 80:
                    change = {
                        'device_id': device_id,
                        'radio': 'na',
                        'ht': '80',
                        'min_rssi_enabled': True,
                        'min_rssi': -75,
                    }
                    for move in channel_moves:
                        if (
                            move.name_contains in name
                            and radio.get('channel') == move.from_channel
                        ):
                            change['channel'] = move.to_channel
                            break
                    changes.append(change)

            elif radio_id == 'ng':  # 2.4GHz
                # tx_power=None means auto (typically 16-23 dBm) — reduce to 12
                current_power = radio.get('tx_power')
                if current_power is None or current_power > 12:
                    changes.append(
                        {
                            'device_id': device_id,
                            'radio': 'ng',
                            'tx_power_mode': 'custom',
                            'tx_power': 12,
                            'min_rssi_enabled': True,
                            'min_rssi': -75,
                        }
                    )

    return changes


# ─── MCP Tool Handlers ────────────────────────────────────────────────────────


async def snapshot_radio_config_mcp() -> dict:
    """Snapshot current radio configuration for all APs.

    When to use this tool:
    - Before making any radio configuration changes
    - To create a restore point for rollback
    - As part of a change management workflow

    Returns:
        Snapshot data: AP count, the absolute path written (under
        ``$XDG_STATE_HOME/unifi_mapper/``, never the working directory) and the exact
        ``unifi-mapper radio restore --snapshot <path>`` command, path shell-quoted. The
        restore previews by default.
    """
    path = default_radio_snapshot_path()
    snapshot = await snapshot_radio_config(output_path=path)
    return {
        'status': 'saved',
        'aps_captured': len(snapshot['aps']),
        'file': str(path),
        'restore_command': restore_command(path),
        'timestamp': snapshot['timestamp'],
    }


async def apply_radio_optimization_mcp() -> list[dict]:
    """Apply recommended radio optimisations to all APs.

    Applies: 80MHz on 5GHz, reduced 2.4GHz Tx power, min RSSI -75.
    Auto-snapshots before applying for rollback safety.

    When to use this tool:
    - After reviewing optimize_radio_channels recommendations
    - When 5GHz is on narrow channel widths (20/40MHz)
    - When 2.4GHz Tx power is too high causing co-channel interference

    Returns:
        List of per-device apply results
    """
    from unifi_mapper.core.utils.client import UniFiClient

    # Snapshot first, under the XDG state directory
    await snapshot_radio_config(
        output_path=default_radio_snapshot_path(RADIO_PRE_OPTIMIZATION_FILENAME)
    )

    # Get devices and build plan
    async with UniFiClient() as client:
        devices = await client.get_devices()

    changes = build_optimisation_plan(devices, channel_moves_from_env())
    if not changes:
        return [{'status': 'NO_CHANGES', 'message': 'Config already optimal'}]

    return await apply_radio_config(changes, dry_run=False)


async def restore_radio_config_mcp(snapshot_path: str | None = None) -> list[dict]:
    """Restore radio configuration from a snapshot file.

    When to use this tool:
    - After applying changes that caused issues
    - To rollback to a known-good configuration
    - When Wi-Fi performance degraded after optimization

    Args:
        snapshot_path: Path to snapshot JSON file (default:
            ``$XDG_STATE_HOME/unifi_mapper/radio-snapshot.json``, the file
            ``snapshot_radio_config`` writes)

    Returns:
        List of per-device restore results
    """
    return await restore_radio_config(snapshot_path, dry_run=False)
