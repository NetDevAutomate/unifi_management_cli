"""The per-VLAN traffic store: SQLite under the XDG state directory, rollups and reports.

The store is written only by ``unifi-mapper vlan-traffic sample`` (one SSH read of the
gateway's bridge byte counters, ``analysis/vlan_traffic.py``) and ``vlan-traffic rollup``.
Reading it contacts nothing, so the two MCP tools here, ``get_vlan_traffic_report`` and
``list_vlan_traffic_periods``, need no credentials (``credentials: none``, ``open_world:
false``): this module imports no client. They read the default store only, in a worker
thread, so a read waiting on the busy timeout never stalls the event loop.

The store is ``state_dir() / 'vlan-traffic.sqlite3'`` (``$XDG_STATE_HOME/unifi_mapper/``,
never a path relative to the working directory); the CLI's ``--db`` names another. A read
opens it ``mode=ro`` through a file URI built with ``Path.resolve().as_uri()`` (so a ``?``,
``#`` or ``%`` in the path can't break it) and never creates the file or its schema. SQLite's
errors are mapped by name (:func:`_store_error`): a missing store is ``NO_DATA`` (run
``vlan-traffic sample``), a hot journal a crashed sampler left (``SQLITE_READONLY_ROLLBACK``,
which a read-only handle can't roll back) asks for ``vlan-traffic rollup`` (a writable open
rolls it back), a lock held past the 5 s busy timeout is "store busy", anything else "store
unreadable". The journal mode is SQLite's default (``DELETE``), so a read-only open needs no
``-shm`` file. A new store is ``0o600``, and a missing directory is created ``0o700`` (an
existing one keeps its mode).

Ported from the prototype (a local archive, not in the repo): the schema, ``compute_rates``,
the rollup arithmetic (a high-water mark per tier, the per-VLAN boundary carry) and the
report and coverage queries are the prototype's. The prototype's tier timing was broken and is replaced
(issue 069): it rolled an hour only once it was 8 days old and a
day once about 61 days old, and read ``1w`` from the hourly tier, so ``1w`` was always empty
and ``1m`` and ``1y`` left out the newest 8 and about 61 days. Now ``1w`` reads raw samples,
:func:`run_rollups` rolls every complete hour and day (after a grace) and recomputes a
trailing window, and a row is pruned only once its bucket has been rolled. Adapted besides:
WAL dropped, the ``UNIFI_VLAN_TRAFFIC_DB`` override replaced by an explicit path,
``run_rollups`` made synchronous (it never awaited), and the reads split from the MCP
handlers.
"""

import asyncio
import os
import sqlite3
import time
from collections.abc import Iterable
from loguru import logger
from pathlib import Path
from pydantic import Field
from typing import Annotated, Any, Literal
from unifi_mapper.analysis.port_counter_baseline import state_dir
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError


DB_FILENAME = 'vlan-traffic.sqlite3'
BUSY_TIMEOUT_SECONDS = 5.0
# Raw samples are kept this long (the 1w report reads them), then pruned once rolled.
RAW_RETENTION_SECONDS = 8 * 24 * 3600
# Hourly rows are kept this long (the 1m report reads them), then pruned once rolled.
HOURLY_RETENTION_SECONDS = 60 * 24 * 3600
# A bucket is complete, and rolled, once it ended at least twice the sampling interval ago,
# and never less than this, so a sample written just after the bucket's end is counted.
MIN_GRACE_SECONDS = 300
# Every run also recomputes the newest complete hours and day, so a row written straight into
# the table (not through insert_samples, which marks its hour dirty) still counts when a run
# comes soon enough; the sampler's own late writes are caught by the dirty buckets (issue 071).
TRAILING_HOURS = 2
TRAILING_DAYS = 1
# The newest raw timestamps the sampling interval (their median gap) is measured over.
INTERVAL_STAMPS = 101
# A gap between consecutive rows wider than the tier's spacing plus this is a coverage gap.
GAP_THRESHOLD_SECONDS = 300
# The spacing the coverage report expects between raw samples (sizes the gap check), and the
# sampling interval assumed until the store holds two samples.
DEFAULT_SAMPLE_INTERVAL_SECONDS = 60
SAMPLE_HINT = 'Run `unifi-mapper vlan-traffic sample` to take a sample'
RECOVERY_MESSAGE = 'store needs recovery: run unifi-mapper vlan-traffic rollup'

Period = Literal['now', '1d', '1w', '1m', '1y']
_PERIOD_TIERS = {'now': 'raw', '1d': 'raw', '1w': 'raw', '1m': 'hourly', '1y': 'daily'}
_PERIOD_SECONDS = {
    'now': 300,
    '1d': 24 * 3600,
    '1w': 7 * 24 * 3600,
    '1m': 30 * 24 * 3600,
    '1y': 365 * 24 * 3600,
}
_TIER_METHODOLOGY: dict[str, dict[str, Any]] = {
    'raw': {
        'interval_s': None,
        'caveats': [
            'Raw samples (the store keeps 8 days of them); averages and peaks are exact within '
            'the sampled window. The first sample in the window is paired with the one before.',
            'A VLAN at 0% valid samples had no measured interval (a first sample, a '
            'counter reset, or a sampler outage), so its zero rates are not a measurement.',
            'An interval across a sampler outage (two samples further apart than the gap '
            'threshold plus the sampling grace) gives no rate: its sample counts, so '
            'valid_sample_pct drops.',
        ],
    },
    'hourly': {
        'interval_s': 3600,
        'caveats': [
            'Hourly-rollup data: averages are the mean of per-sample rates within each hour, '
            'and peaks are the largest sample rate seen in that hour; bursts shorter than the '
            'sampling interval are under-represented in every tier.',
            'Only complete hours that `vlan-traffic rollup` has rolled are included: run it '
            '(hourly, say) to keep this view current.',
        ],
    },
    'daily': {
        'interval_s': 86400,
        'caveats': [
            'Daily-rollup data: a rollup of a rollup. A daily peak is the largest hourly peak '
            'of the day, so it is still the largest sample rate in its window; bursts shorter '
            'than the sampling interval are under-represented in every tier.',
            'Only complete days that `vlan-traffic rollup` has rolled are included.',
        ],
    },
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_samples (
    ts_utc INTEGER NOT NULL,
    vlan_id INTEGER NOT NULL,
    network_name TEXT NOT NULL,
    iface TEXT NOT NULL,
    rx_bytes INTEGER NOT NULL,
    tx_bytes INTEGER NOT NULL,
    PRIMARY KEY (ts_utc, vlan_id)
);

CREATE TABLE IF NOT EXISTS hourly_rollup (
    hour_utc INTEGER NOT NULL,
    vlan_id INTEGER NOT NULL,
    network_name TEXT NOT NULL,
    avg_rx_bps REAL NOT NULL,
    avg_tx_bps REAL NOT NULL,
    peak_rx_bps REAL NOT NULL,
    peak_tx_bps REAL NOT NULL,
    sample_count INTEGER NOT NULL,
    PRIMARY KEY (hour_utc, vlan_id)
);

CREATE TABLE IF NOT EXISTS daily_rollup (
    day_utc INTEGER NOT NULL,
    vlan_id INTEGER NOT NULL,
    network_name TEXT NOT NULL,
    avg_rx_bps REAL NOT NULL,
    avg_tx_bps REAL NOT NULL,
    peak_rx_bps REAL NOT NULL,
    peak_tx_bps REAL NOT NULL,
    sample_count INTEGER NOT NULL,
    PRIMARY KEY (day_utc, vlan_id)
);

CREATE TABLE IF NOT EXISTS rollup_state (
    tier TEXT PRIMARY KEY,
    last_rolled_bucket INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dirty_buckets (
    tier TEXT NOT NULL,
    bucket INTEGER NOT NULL,
    PRIMARY KEY (tier, bucket)
);
"""


def default_db_path() -> Path:
    """Return ``state_dir() / DB_FILENAME`` (read at call time; nothing is created)."""
    return state_dir() / DB_FILENAME


# --- opening the store ---------------------------------------------------------------------


def _store_error(error: sqlite3.Error, path: Path, *, writing: bool) -> ToolError:
    """Map an SQLite error to the tool error a caller shows, by SQLite's error name."""
    name = getattr(error, 'sqlite_errorname', None) or type(error).__name__
    logger.warning('VLAN traffic store {}: {}', path.name, name)
    if name == 'SQLITE_READONLY_ROLLBACK':
        return ToolError(message=RECOVERY_MESSAGE, error_code=ErrorCodes.API_ERROR)
    if name.startswith('SQLITE_BUSY'):
        return ToolError(
            message=f'store busy: locked for more than {BUSY_TIMEOUT_SECONDS:g} s',
            error_code=ErrorCodes.API_ERROR,
            suggestion='A sample or a rollup is running; try again in a moment',
        )
    if writing:
        return ToolError(
            message=f'cannot write the VLAN traffic store {path}: {name}',
            error_code=ErrorCodes.API_ERROR,
            suggestion='Check the store path is writable (--db names another)',
        )
    return ToolError(message=f'store unreadable: {name}', error_code=ErrorCodes.API_ERROR)


def _create_private(path: Path) -> None:
    """Create the directory (0o700) and an empty store file (0o600) when they are missing."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass  # another sampler created it first
    except OSError as e:
        reason = e.strerror or type(e).__name__
        raise ToolError(
            message=f'cannot write the VLAN traffic store {path}: {reason}',
            error_code=ErrorCodes.API_ERROR,
            suggestion='Check the store path is writable (--db names another)',
        ) from None


def open_store(path: Path, *, writable: bool) -> sqlite3.Connection:
    """Open the store: writable (creating it and its schema) or read-only (never creating).

    Args:
        path: The store's path.
        writable: Open for ``sample`` and ``rollup``; otherwise ``mode=ro`` through a file URI.

    Returns:
        An open connection with the busy timeout set.

    Raises:
        ToolError: ``NO_DATA`` for a missing store on a read, ``API_ERROR`` from
            :func:`_store_error`.
    """
    path = Path(path)
    if writable:
        _create_private(path)
        try:
            conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
            conn.executescript(_SCHEMA)
        except sqlite3.Error as e:
            raise _store_error(e, path, writing=True) from None
        return conn
    if not path.exists():
        raise ToolError(
            message=f'No VLAN traffic store at {path}',
            error_code=ErrorCodes.NO_DATA,
            suggestion=SAMPLE_HINT,
        )
    uri = path.resolve().as_uri() + '?mode=ro'
    try:
        return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS)
    except sqlite3.Error as e:
        raise _store_error(e, path, writing=False) from None


def insert_samples(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write one sample's rows (``ts_utc, vlan_id, network_name, iface, rx/tx_bytes``) at once.

    The same transaction marks each hour a row lands in dirty (``dirty_buckets``), so the
    next :func:`run_rollups` recomputes that hour, and its day, however late the row is
    written (issue 071).
    """
    conn = open_store(path, writable=True)
    try:
        with conn:
            conn.executemany(
                'INSERT OR REPLACE INTO raw_samples '
                '(ts_utc, vlan_id, network_name, iface, rx_bytes, tx_bytes) '
                'VALUES (:ts_utc, :vlan_id, :network_name, :iface, :rx_bytes, :tx_bytes)',
                rows,
            )
            _mark_dirty(conn, 'hourly', (floor_to_hour(int(row['ts_utc'])) for row in rows))
    except sqlite3.Error as e:
        raise _store_error(e, path, writing=True) from None
    finally:
        conn.close()


# --- pure functions: rates and rollups (the prototype's) --------------------------------------------


def compute_rates(
    prev_sample: dict[str, Any] | None,
    cur_sample: dict[str, Any],
    *,
    max_interval: int | None = None,
) -> dict[str, float] | None:
    """Return the interval's ``{rx_bps, tx_bps}``, reset-aware and gap-aware. Pure.

    Cumulative interface byte counters reset on an interface flap or a gateway reboot, so a
    negative delta on either counter means the interval has no honest rate (as
    ``core/utils/counters.retry_delta`` treats a reset). An interval longer than
    ``max_interval`` spans a sampler outage: averaging days of traffic into one "current"
    rate is not a measurement either (issue 072).

    Args:
        prev_sample: The previous ``{ts_utc, rx_bytes, tx_bytes}``, or None for the first.
        cur_sample: The current one.
        max_interval: The longest interval that counts as a measurement, in seconds
            (:func:`max_measured_interval`); None for no bound.

    Returns:
        The rates, or None with no previous sample, a non-positive interval, an interval
        past the bound, or a reset.
    """
    if prev_sample is None:
        return None
    dt = cur_sample['ts_utc'] - prev_sample['ts_utc']
    if dt <= 0:
        return None
    if max_interval is not None and dt > max_interval:
        return None
    d_rx = cur_sample['rx_bytes'] - prev_sample['rx_bytes']
    d_tx = cur_sample['tx_bytes'] - prev_sample['tx_bytes']
    if d_rx < 0 or d_tx < 0:
        return None
    return {'rx_bps': (d_rx * 8) / dt, 'tx_bps': (d_tx * 8) / dt}


def max_measured_interval(grace: int) -> int:
    """The longest interval between two samples that is a measurement, not a gap. Pure.

    :data:`GAP_THRESHOLD_SECONDS` plus the sampling grace (:func:`sampling_grace`: twice the
    measured sampling interval, at least 5 minutes), so a missed sample or two is still an
    honest average and a sampler outage is not.
    """
    return GAP_THRESHOLD_SECONDS + grace


def _rollup(rows: list[dict[str, Any]], bucket_key: str) -> list[dict[str, Any]]:
    """Average and peak rate rows per ``(bucket, vlan_id)``. Pure."""
    buckets: dict[tuple[int, int], dict[str, Any]] = {}
    for row in rows:
        agg = buckets.setdefault(
            (row['bucket'], row['vlan_id']),
            {
                bucket_key: row['bucket'],
                'vlan_id': row['vlan_id'],
                'network_name': row['network_name'],
                '_rx_sum': 0.0,
                '_tx_sum': 0.0,
                'peak_rx_bps': 0.0,
                'peak_tx_bps': 0.0,
                'sample_count': 0,
            },
        )
        agg['_rx_sum'] += row['rx_bps']
        agg['_tx_sum'] += row['tx_bps']
        agg['peak_rx_bps'] = max(agg['peak_rx_bps'], row['rx_bps'])
        agg['peak_tx_bps'] = max(agg['peak_tx_bps'], row['tx_bps'])
        agg['sample_count'] += 1
    return [
        {
            bucket_key: agg[bucket_key],
            'vlan_id': agg['vlan_id'],
            'network_name': agg['network_name'],
            'avg_rx_bps': agg['_rx_sum'] / agg['sample_count'],
            'avg_tx_bps': agg['_tx_sum'] / agg['sample_count'],
            'peak_rx_bps': agg['peak_rx_bps'],
            'peak_tx_bps': agg['peak_tx_bps'],
            'sample_count': agg['sample_count'],
        }
        for agg in buckets.values()
    ]


def rollup_hour(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold interval rate rows (``bucket`` floored to the hour) into per-hour rows. Pure."""
    return _rollup(rows, 'hour_utc')


def rollup_day(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold hourly rows (``bucket`` floored to the day) into per-day rows. Pure."""
    return _rollup(rows, 'day_utc')


def floor_to_hour(ts_utc: int) -> int:
    """Floor a UTC epoch time to the start of its hour."""
    return (ts_utc // 3600) * 3600


def floor_to_day(ts_utc: int) -> int:
    """Floor a UTC epoch time to the start of its day."""
    return (ts_utc // 86400) * 86400


# --- run_rollups: every complete bucket, recomputed, pruned only once rolled ---------------


def _get_high_water_mark(conn: sqlite3.Connection, tier: str) -> int | None:
    row = conn.execute(
        'SELECT last_rolled_bucket FROM rollup_state WHERE tier = ?', (tier,)
    ).fetchone()
    return int(row[0]) if row is not None else None


def _set_high_water_mark(conn: sqlite3.Connection, tier: str, bucket: int) -> None:
    conn.execute(
        'INSERT OR REPLACE INTO rollup_state (tier, last_rolled_bucket) VALUES (?, ?)',
        (tier, bucket),
    )


def _mark_dirty(conn: sqlite3.Connection, tier: str, buckets: Iterable[int]) -> None:
    """Record buckets of ``tier`` whose source rows changed, so a run recomputes them."""
    conn.executemany(
        'INSERT OR IGNORE INTO dirty_buckets (tier, bucket) VALUES (?, ?)',
        [(tier, bucket) for bucket in sorted(set(buckets))],
    )


def _dirty_buckets(conn: sqlite3.Connection, tier: str, upto: int) -> list[int]:
    """The dirty buckets of ``tier`` that are complete (``<= upto``), oldest first."""
    rows = conn.execute(
        'SELECT bucket FROM dirty_buckets WHERE tier = ? AND bucket <= ? ORDER BY bucket',
        (tier, upto),
    ).fetchall()
    return [int(row[0]) for row in rows]


def _clear_dirty(conn: sqlite3.Connection, tier: str, upto: int) -> None:
    conn.execute('DELETE FROM dirty_buckets WHERE tier = ? AND bucket <= ?', (tier, upto))


def sampling_grace(stamps: Iterable[int]) -> int:
    """How long after its end a bucket counts as complete: twice the sampling interval. Pure.

    Args:
        stamps: Raw sample times (the newest :data:`INTERVAL_STAMPS` are enough); the
            sampling interval is the median gap between them, or
            :data:`DEFAULT_SAMPLE_INTERVAL_SECONDS` without two distinct times.

    Returns:
        Twice the interval, and never less than :data:`MIN_GRACE_SECONDS`, in seconds.
    """
    ordered = sorted(set(stamps))
    gaps = sorted(b - a for a, b in zip(ordered, ordered[1:], strict=False))
    interval = gaps[len(gaps) // 2] if gaps else DEFAULT_SAMPLE_INTERVAL_SECONDS
    return max(2 * interval, MIN_GRACE_SECONDS)


def _first_bucket(
    mark: int | None, earliest: int | None, last: int, size: int, trailing: int
) -> int | None:
    """The first bucket a run (re)computes, or None when no bucket is complete.

    The bucket after the tier's high-water mark, or the first of the trailing window if
    that is older (a late sample there is then counted); for a tier never rolled, the
    bucket of its earliest data.
    """
    if mark is None:
        first = earliest
    else:
        first = min(mark + size, last - (trailing - 1) * size)
    return first if first is not None and first <= last else None


def _roll_hours(
    conn: sqlite3.Connection, start: int, last: int, max_interval: int | None = None
) -> tuple[int, int]:
    """(Re)compute the hourly row of every hour from ``start`` to ``last``, each in full.

    Each VLAN's samples in the range are paired in time order, the first with that VLAN's
    newest earlier sample, so a recomputed hour equals its first computation plus any late
    sample. A pair further apart than ``max_interval`` (the carry across a sampler outage,
    or one inside the range) is a gap and gives no rate (issue 072). Rows are written with
    ``INSERT OR REPLACE``: recomputed, never accumulated.

    Returns:
        ``(raw rows read in the range, hourly rows written)``.
    """
    raw = conn.execute(
        'SELECT ts_utc, vlan_id, network_name, rx_bytes, tx_bytes FROM raw_samples '
        'WHERE ts_utc >= ? AND ts_utc < ? '
        'UNION ALL '
        'SELECT r.ts_utc, r.vlan_id, r.network_name, r.rx_bytes, r.tx_bytes '
        'FROM raw_samples AS r JOIN (SELECT vlan_id, MAX(ts_utc) AS ts FROM raw_samples '
        'WHERE ts_utc < ? GROUP BY vlan_id) AS p ON r.vlan_id = p.vlan_id AND r.ts_utc = p.ts '
        'ORDER BY 2, 1',
        (start, last + 3600, start),
    ).fetchall()
    rate_rows: list[dict[str, Any]] = []
    prev_by_vlan: dict[int, dict[str, Any]] = {}
    read = 0
    for row in raw:
        cur = {'ts_utc': row['ts_utc'], 'rx_bytes': row['rx_bytes'], 'tx_bytes': row['tx_bytes']}
        rates = compute_rates(prev_by_vlan.get(row['vlan_id']), cur, max_interval=max_interval)
        prev_by_vlan[row['vlan_id']] = cur
        bucket = floor_to_hour(row['ts_utc'])
        if bucket < start:
            continue  # the earlier sample a range's first interval starts from
        read += 1
        if rates is not None:
            rate_rows.append(
                {
                    'bucket': bucket,
                    'vlan_id': row['vlan_id'],
                    'network_name': row['network_name'],
                    **rates,
                }
            )
    hourly = rollup_hour(rate_rows)
    conn.executemany(
        'INSERT OR REPLACE INTO hourly_rollup (hour_utc, vlan_id, network_name, avg_rx_bps, '
        'avg_tx_bps, peak_rx_bps, peak_tx_bps, sample_count) VALUES (:hour_utc, :vlan_id, '
        ':network_name, :avg_rx_bps, :avg_tx_bps, :peak_rx_bps, :peak_tx_bps, :sample_count)',
        hourly,
    )
    return read, len(hourly)


def _roll_days(conn: sqlite3.Connection, start: int, last: int) -> tuple[int, int]:
    """(Re)compute the daily row of every day from ``start`` to ``last`` from all its hours.

    Returns:
        ``(hourly rows read, daily rows written)``.
    """
    source = conn.execute(
        'SELECT hour_utc, vlan_id, network_name, avg_rx_bps, avg_tx_bps, peak_rx_bps, '
        'peak_tx_bps FROM hourly_rollup WHERE hour_utc >= ? AND hour_utc < ? '
        'ORDER BY vlan_id, hour_utc',
        (start, last + 86400),
    ).fetchall()
    daily = rollup_day(
        [
            {
                'bucket': floor_to_day(row['hour_utc']),
                'vlan_id': row['vlan_id'],
                'network_name': row['network_name'],
                'rx_bps': row['avg_rx_bps'],
                'tx_bps': row['avg_tx_bps'],
            }
            for row in source
        ]
    )
    # The daily peak is the max of the hourly peaks, not of the hourly averages fed above.
    peaks: dict[tuple[int, int], tuple[float, float]] = {}
    for row in source:
        key = (floor_to_day(row['hour_utc']), row['vlan_id'])
        rx, tx = peaks.get(key, (0.0, 0.0))
        peaks[key] = (max(rx, row['peak_rx_bps']), max(tx, row['peak_tx_bps']))
    for row in daily:
        row['peak_rx_bps'], row['peak_tx_bps'] = peaks.get(
            (row['day_utc'], row['vlan_id']), (0.0, 0.0)
        )
    conn.executemany(
        'INSERT OR REPLACE INTO daily_rollup (day_utc, vlan_id, network_name, avg_rx_bps, '
        'avg_tx_bps, peak_rx_bps, peak_tx_bps, sample_count) VALUES (:day_utc, :vlan_id, '
        ':network_name, :avg_rx_bps, :avg_tx_bps, :peak_rx_bps, :peak_tx_bps, :sample_count)',
        daily,
    )
    return len(source), len(daily)


def _prune_raw(conn: sqlite3.Connection, cutoff: int) -> int:
    """Delete raw samples before ``cutoff`` but each VLAN's newest one; return the count.

    The kept sample is the one the next interval starts from, so no interval is lost.
    """
    cursor = conn.execute(
        'DELETE FROM raw_samples WHERE ts_utc < ? AND ts_utc NOT IN '
        '(SELECT MAX(ts_utc) FROM raw_samples WHERE ts_utc < ? GROUP BY vlan_id)',
        (cutoff, cutoff),
    )
    return max(cursor.rowcount, 0)


def _prune_hourly(conn: sqlite3.Connection, cutoff: int) -> int:
    """Delete the hourly rows of hours before ``cutoff``; return the count."""
    cursor = conn.execute('DELETE FROM hourly_rollup WHERE hour_utc < ?', (cutoff,))
    return max(cursor.rowcount, 0)


def _measured_grace(conn: sqlite3.Connection) -> int:
    """The sampling grace from the newest :data:`INTERVAL_STAMPS` raw sample times."""
    newest = conn.execute(
        'SELECT DISTINCT ts_utc FROM raw_samples ORDER BY ts_utc DESC LIMIT ?',
        (INTERVAL_STAMPS,),
    ).fetchall()
    return sampling_grace(row[0] for row in newest)


def _run_rollups(conn: sqlite3.Connection, now: int) -> dict[str, int]:
    """One rollup run at ``now`` on an open, writable store; see :func:`run_rollups`."""
    grace = _measured_grace(conn)
    max_interval = max_measured_interval(grace)
    last_hour = floor_to_hour(now - grace) - 3600  # the newest complete hour
    last_day = floor_to_day(now - grace) - 86400  # the newest complete day
    counts: dict[str, int] = dict.fromkeys(
        (
            'raw_rows_rolled',
            'hourly_rows_written',
            'hourly_rows_rolled',
            'daily_rows_written',
            'raw_rows_pruned',
            'hourly_rows_pruned',
        ),
        0,
    )

    hour_mark = _get_high_water_mark(conn, 'hourly')
    earliest = conn.execute('SELECT MIN(ts_utc) FROM raw_samples').fetchone()[0]
    first_hour = _first_bucket(
        hour_mark,
        None if earliest is None else floor_to_hour(earliest),
        last_hour,
        3600,
        TRAILING_HOURS,
    )
    # Hours from here on are whole: no earlier run can have pruned them (its cutoff was no
    # later than this one's). A dirty hour before it was pruned, or is about to be, so it is
    # dropped rather than rewritten from the carry sample alone.
    whole_hours_from = None if hour_mark is None else _raw_cutoff(now, hour_mark)
    dirty_days: set[int] = set()
    if first_hour is not None:
        counts['raw_rows_rolled'], counts['hourly_rows_written'] = _roll_hours(
            conn, first_hour, last_hour, max_interval
        )
        hour_mark = last_hour if hour_mark is None else max(hour_mark, last_hour)
        _set_high_water_mark(conn, 'hourly', hour_mark)
    for hour in _dirty_buckets(conn, 'hourly', last_hour):
        if first_hour is not None and hour >= first_hour:
            continue  # recomputed above, and its day by the daily range below
        if whole_hours_from is not None and hour < whole_hours_from:
            continue
        read, written = _roll_hours(conn, hour, hour, max_interval)
        counts['raw_rows_rolled'] += read
        counts['hourly_rows_written'] += written
        dirty_days.add(floor_to_day(hour))
    _clear_dirty(conn, 'hourly', last_hour)
    _mark_dirty(conn, 'daily', dirty_days)

    day_mark = _get_high_water_mark(conn, 'daily')
    earliest_hour = conn.execute('SELECT MIN(hour_utc) FROM hourly_rollup').fetchone()[0]
    first_day = _first_bucket(
        day_mark,
        None if earliest_hour is None else floor_to_day(earliest_hour),
        last_day,
        86400,
        TRAILING_DAYS,
    )
    whole_days_from = None if day_mark is None else _hourly_cutoff(now, day_mark)
    if first_day is not None:
        counts['hourly_rows_rolled'], counts['daily_rows_written'] = _roll_days(
            conn, first_day, last_day
        )
        day_mark = last_day if day_mark is None else max(day_mark, last_day)
        _set_high_water_mark(conn, 'daily', day_mark)
    for day in _dirty_buckets(conn, 'daily', last_day):
        if first_day is not None and day >= first_day:
            continue  # recomputed above
        if whole_days_from is not None and day < whole_days_from:
            continue
        read, written = _roll_days(conn, day, day)
        counts['hourly_rows_rolled'] += read
        counts['daily_rows_written'] += written
    _clear_dirty(conn, 'daily', last_day)

    # Retention on bucket boundaries, and never a row whose hour (or day) is not rolled yet,
    # so an hour (or a day) is kept whole or not at all and no bucket is ever recomputed
    # from part of its data.
    if hour_mark is not None:
        counts['raw_rows_pruned'] = _prune_raw(conn, _raw_cutoff(now, hour_mark))
    if day_mark is not None:
        counts['hourly_rows_pruned'] = _prune_hourly(conn, _hourly_cutoff(now, day_mark))
    return counts


def _raw_cutoff(now: int, hour_mark: int) -> int:
    """The hour boundary before which raw samples are past retention and rolled."""
    return floor_to_hour(min(now - RAW_RETENTION_SECONDS, hour_mark + 3600))


def _hourly_cutoff(now: int, day_mark: int) -> int:
    """The day boundary before which hourly rows are past retention and rolled."""
    return floor_to_day(min(now - HOURLY_RETENTION_SECONDS, day_mark + 86400))


def run_rollups(path: Path | None = None, *, now: int | None = None) -> dict[str, int]:
    """Roll every complete hour and day of samples up, then prune what is past retention.

    Every complete hour of raw samples becomes an hourly row and every complete day of hourly
    rows a daily row; raw samples are pruned after 8 days and hourly rows after 60, once
    rolled, and on hour and day boundaries only. A bucket is complete once it ended at least
    the grace ago (:func:`sampling_grace`: twice the sampling interval, at least 5 minutes).
    Each run computes every complete bucket after a tier's high-water mark (``rollup_state``),
    recomputes the newest :data:`TRAILING_HOURS` hours and :data:`TRAILING_DAYS` day, and
    recomputes every complete hour that :func:`insert_samples` has marked dirty since the last
    run (``dirty_buckets``), and the day of each, so a sample reaches its hourly and daily rows
    however late the sampler wrote it (issue 071). Each row is computed in full from the tier
    below and written with ``INSERT OR REPLACE``, so two runs give identical rows, whatever
    the cadence. A dirty hour whose samples are past retention is dropped, never rewritten
    from the carry sample alone. A store the prototype's code left (hours rolled only once
    8 days old) upgrades in place on its first run: every hour after its mark is rolled from
    raw, so none is skipped; a store made before the dirty table existed gains it on its
    first writable open. Opening the store writable also rolls back a hot journal a crashed
    sampler left, so this recovers a store a read reported as needing recovery.

    Args:
        path: The store (default :func:`default_db_path`).
        now: The time to roll at (default the clock), for tests.

    Returns:
        ``raw_rows_rolled``, ``hourly_rows_written``, ``hourly_rows_rolled``,
        ``daily_rows_written``, ``raw_rows_pruned`` and ``hourly_rows_pruned``.
    """
    store = default_db_path() if path is None else Path(path)
    conn = open_store(store, writable=True)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            return _run_rollups(conn, int(time.time()) if now is None else now)
    except sqlite3.Error as e:
        raise _store_error(e, store, writing=True) from None
    finally:
        conn.close()


# --- the report and the coverage (the prototype's queries, each period on its own tier) -------------


def _tier_for_period(period: str) -> str:
    tier = _PERIOD_TIERS.get(period)
    if tier is None:
        raise ToolError(
            message=f'Unknown period {period!r}',
            error_code=ErrorCodes.CONFIG_INVALID,
            suggestion="Use one of: 'now', '1d', '1w', '1m', '1y'.",
        )
    return tier


def _empty_aggregate(name: str) -> dict[str, Any]:
    return {
        'network_name': name,
        'rx_sum': 0.0,
        'tx_sum': 0.0,
        'peak_rx_bps': 0.0,
        'peak_tx_bps': 0.0,
        'valid_intervals': 0,
        'samples': 0,
    }


def _raw_rates(conn: sqlite3.Connection, since: int, until: int) -> dict[int, dict[str, Any]]:
    """Aggregate raw samples in ``[since, until]`` into per-VLAN averages and peaks.

    Each VLAN's first sample in the window is paired with its newest sample before the window,
    so the window's first interval counts (at a 5-minute cadence, ``now`` holds one sample).
    A pair further apart than :func:`max_measured_interval` spans a sampler outage: the later
    sample counts in ``samples`` but gives no rate, so ``valid_sample_pct`` drops (issue 072).
    """
    max_interval = max_measured_interval(_measured_grace(conn))
    prev_by_vlan: dict[int, dict[str, Any]] = {
        row['vlan_id']: {
            'ts_utc': row['ts_utc'],
            'rx_bytes': row['rx_bytes'],
            'tx_bytes': row['tx_bytes'],
        }
        for row in conn.execute(
            'SELECT r.ts_utc, r.vlan_id, r.rx_bytes, r.tx_bytes FROM raw_samples AS r '
            'JOIN (SELECT vlan_id, MAX(ts_utc) AS ts FROM raw_samples WHERE ts_utc < ? '
            'GROUP BY vlan_id) AS p ON r.vlan_id = p.vlan_id AND r.ts_utc = p.ts',
            (since,),
        )
    }
    result: dict[int, dict[str, Any]] = {}
    for row in conn.execute(
        'SELECT ts_utc, vlan_id, network_name, rx_bytes, tx_bytes FROM raw_samples '
        'WHERE ts_utc >= ? AND ts_utc <= ? ORDER BY vlan_id, ts_utc',
        (since, until),
    ):
        cur = {'ts_utc': row['ts_utc'], 'rx_bytes': row['rx_bytes'], 'tx_bytes': row['tx_bytes']}
        rates = compute_rates(prev_by_vlan.get(row['vlan_id']), cur, max_interval=max_interval)
        prev_by_vlan[row['vlan_id']] = cur
        agg = result.setdefault(row['vlan_id'], _empty_aggregate(row['network_name']))
        agg['samples'] += 1
        if rates is not None:
            agg['rx_sum'] += rates['rx_bps']
            agg['tx_sum'] += rates['tx_bps']
            agg['peak_rx_bps'] = max(agg['peak_rx_bps'], rates['rx_bps'])
            agg['peak_tx_bps'] = max(agg['peak_tx_bps'], rates['tx_bps'])
            agg['valid_intervals'] += 1
    return result


def _rollup_rates(
    conn: sqlite3.Connection, tier: str, since: int, until: int
) -> dict[int, dict[str, Any]]:
    """Aggregate the hourly or daily rows of buckets in ``[since, until]`` per VLAN."""
    table, column = (
        ('hourly_rollup', 'hour_utc') if tier == 'hourly' else ('daily_rollup', 'day_utc')
    )
    result: dict[int, dict[str, Any]] = {}
    for row in conn.execute(
        f'SELECT vlan_id, network_name, avg_rx_bps, avg_tx_bps, peak_rx_bps, peak_tx_bps '
        f'FROM {table} WHERE {column} >= ? AND {column} <= ? ORDER BY vlan_id, {column}',
        (since, until),
    ):
        agg = result.setdefault(row['vlan_id'], _empty_aggregate(row['network_name']))
        agg['samples'] += 1
        agg['rx_sum'] += row['avg_rx_bps']
        agg['tx_sum'] += row['avg_tx_bps']
        agg['peak_rx_bps'] = max(agg['peak_rx_bps'], row['peak_rx_bps'])
        agg['peak_tx_bps'] = max(agg['peak_tx_bps'], row['peak_tx_bps'])
        agg['valid_intervals'] += 1
    return result


def _read(path: Path | None, query: Any) -> Any:
    """Run ``query(conn)`` on a read-only handle, mapping SQLite's errors by name."""
    store = default_db_path() if path is None else Path(path)
    conn = open_store(store, writable=False)
    conn.row_factory = sqlite3.Row
    try:
        return query(conn)
    except sqlite3.Error as e:
        raise _store_error(e, store, writing=False) from None
    finally:
        conn.close()


def read_vlan_traffic_report(
    period: str, path: Path | None = None, *, now: int | None = None
) -> dict[str, Any]:
    """Per-VLAN average and peak throughput over a period, from the store's matching tier.

    ``now``, ``1d`` and ``1w`` read raw samples (kept 8 days), ``1m`` hourly rollups and
    ``1y`` daily rollups, each up to the newest complete hour or day that
    :func:`run_rollups` has rolled; ``methodology`` names the tier and its caveats.

    Args:
        period: ``now``, ``1d``, ``1w``, ``1m`` or ``1y``.
        path: The store (default :func:`default_db_path`).
        now: The end of the period (default the clock), for tests.

    Returns:
        ``period``, ``vlans`` (``network_name``, ``vlan_id``, the averages and peaks in bits
        per second, ``samples``, ``valid_sample_pct``) and ``methodology``.
        ``valid_sample_pct`` is the share of the VLAN's samples (or rollup rows) in the
        period that gave a rate, ``100 * valid / samples``: a first sample with none before
        it, one after a counter reset, and one across a sampler outage (an interval longer
        than :func:`max_measured_interval`) give none. It is not time coverage; for the time
        each tier covers, and its gaps, see :func:`read_vlan_traffic_periods`
        (``vlan-traffic coverage``).

    Raises:
        ToolError: ``CONFIG_INVALID`` for an unknown period, ``NO_DATA`` for a missing
            store, ``API_ERROR`` for a store that can't be read.
    """
    tier = _tier_for_period(period)
    until = int(time.time()) if now is None else now
    since = until - _PERIOD_SECONDS[period]
    aggregates = _read(
        path,
        lambda conn: (
            _raw_rates(conn, since, until)
            if tier == 'raw'
            else _rollup_rates(conn, tier, since, until)
        ),
    )
    vlans = []
    for vlan_id, agg in sorted(aggregates.items()):
        valid = agg['valid_intervals']
        vlans.append(
            {
                'network_name': agg['network_name'],
                'vlan_id': vlan_id,
                'avg_rx_bps': round(agg['rx_sum'] / valid if valid else 0.0, 1),
                'avg_tx_bps': round(agg['tx_sum'] / valid if valid else 0.0, 1),
                'peak_rx_bps': round(agg['peak_rx_bps'], 1),
                'peak_tx_bps': round(agg['peak_tx_bps'], 1),
                'samples': agg['samples'],
                'valid_sample_pct': round(100.0 * valid / agg['samples'], 1)
                if agg['samples']
                else 0.0,
            }
        )
    meta = _TIER_METHODOLOGY[tier]
    return {
        'period': period,
        'vlans': vlans,
        'methodology': {
            'tier_used': tier,
            'interval_s': meta['interval_s'],
            'caveats': list(meta['caveats']),
        },
    }


def _coverage(timestamps: Iterable[int], expected_spacing: int) -> dict[str, Any]:
    """Earliest, latest, count and gaps of one tier's rows.

    A gap is one pair of consecutive samples further apart than ``expected_spacing`` plus
    :data:`GAP_THRESHOLD_SECONDS`. For the raw tier ``expected_spacing`` is the measured grace,
    so that bound is :func:`max_measured_interval`, the one ``report`` rates a pair of samples
    by, and the two agree on what a gap is (issue 089). The key is still ``gaps_over_5min``
    for the readers that have it.
    """
    ts = sorted(timestamps)
    if not ts:
        return {'earliest': None, 'latest': None, 'count': 0, 'gaps_over_5min': 0}
    cutoff = expected_spacing + GAP_THRESHOLD_SECONDS
    gaps = sum(1 for prev, cur in zip(ts, ts[1:], strict=False) if cur - prev > cutoff)
    return {'earliest': ts[0], 'latest': ts[-1], 'count': len(ts), 'gaps_over_5min': gaps}


def read_vlan_traffic_periods(path: Path | None = None) -> dict[str, Any]:
    """What each tier of the store holds, so a 0 average can be told from no data.

    Args:
        path: The store (default :func:`default_db_path`).

    Returns:
        ``raw``, ``hourly`` and ``daily``, each ``{earliest, latest, count,
        gaps_over_5min}`` (None and 0 for an empty tier). A raw gap is a pair of sample
        times further apart than :func:`max_measured_interval`, the same bound ``report``
        rates by (issue 089); an hourly or daily gap is a bucket spacing plus 5 minutes.

    Raises:
        ToolError: ``NO_DATA`` for a missing store, ``API_ERROR`` for one that can't be read.
    """

    def query(conn: sqlite3.Connection) -> dict[str, Any]:
        def stamps(sql: str) -> list[int]:
            return [row[0] for row in conn.execute(sql)]

        return {
            'raw': _coverage(
                stamps('SELECT DISTINCT ts_utc FROM raw_samples'), _measured_grace(conn)
            ),
            'hourly': _coverage(stamps('SELECT DISTINCT hour_utc FROM hourly_rollup'), 3600),
            'daily': _coverage(stamps('SELECT DISTINCT day_utc FROM daily_rollup'), 86400),
        }

    return _read(path, query)


# --- the MCP tools (the default store, read in a thread) -----------------------------------


async def get_vlan_traffic_report(
    period: Annotated[Period, Field(description='now, 1d, 1w, 1m or 1y')],
) -> dict[str, Any]:
    """Per-VLAN throughput over a period, from the local VLAN traffic store. Read-only.

    When to use this tool:
    - Which VLAN carries the traffic now, today, this week, month or year?
    - Average against peak receive and transmit rates per VLAN

    The store is filled by `unifi-mapper vlan-traffic sample` (the gateway's bridge byte
    counters, read over SSH by a person or a schedule; none is published until issue 038 is
    decided). now, 1d and 1w read raw samples (the store keeps 8 days), 1m hourly rollups
    and 1y daily rollups, each up to the newest complete hour or day that `unifi-mapper
    vlan-traffic rollup` has rolled; methodology names the tier. Every tier's peak is the
    largest sample rate in its window (an hourly peak the largest sample rate in the hour,
    a daily peak the largest hourly peak), so bursts shorter than the sampling interval are
    under-represented in every tier. Needs no credentials and sends no request. Run
    list_vlan_traffic_periods first to tell an idle VLAN (0 bps) from a window with no
    samples.

    Args:
        period: now, 1d, 1w, 1m or 1y.

    Returns:
        period, vlans (each with valid_sample_pct, the share of its samples that gave a
        rate, which is not time coverage: see list_vlan_traffic_periods) and methodology.

    Raises:
        ToolError: NO_DATA when there is no store yet; API_ERROR when it is busy, needs
            recovery or can't be read.
    """
    return await asyncio.to_thread(read_vlan_traffic_report, period)


async def list_vlan_traffic_periods() -> dict[str, Any]:
    """What the local VLAN traffic store holds per tier, and its gaps. Read-only.

    When to use this tool:
    - Before get_vlan_traffic_report, to tell an idle VLAN (0 bps) from no samples
    - To see whether sampling has been running (latest sample time, gaps over 5 minutes)

    Needs no credentials and sends no request.

    Returns:
        raw, hourly and daily, each earliest, latest, count and gaps_over_5min.

    Raises:
        ToolError: NO_DATA when there is no store yet; API_ERROR when it is busy, needs
            recovery or can't be read.
    """
    return await asyncio.to_thread(read_vlan_traffic_periods)
