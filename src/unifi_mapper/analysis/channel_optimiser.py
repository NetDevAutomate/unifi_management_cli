"""Auto-channel optimiser for UniFi APs.

Analyses current channel utilization and recommends optimal channel assignments
for both 5GHz and 2.4GHz bands. Generates before/after reports in table and markdown format.
"""

from datetime import datetime
from unifi_mapper.analysis.neighbour_scan import (
    compute_channel_neighbour_score,
    filter_live_rogue_entries,
)
from unifi_mapper.analysis.radio_config import apply_radio_config
from unifi_mapper.analysis.wlan_config import update_wlan_settings
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError


# 5GHz 80MHz-compatible primary channels (non-DFS preferred first)
CHANNELS_5GHZ_80MHZ = [36, 52, 100, 116, 132, 149]
# Non-DFS only
CHANNELS_5GHZ_80MHZ_NO_DFS = [36, 149]
# All usable 5GHz channels at 80MHz (UNII-1, UNII-2, UNII-2e, UNII-3)
CHANNELS_5GHZ_ALL = [
    36,
    40,
    44,
    48,
    52,
    56,
    60,
    64,
    100,
    104,
    108,
    112,
    116,
    120,
    124,
    128,
    132,
    136,
    140,
    144,
    149,
    153,
    157,
    161,
    165,
]

# 2.4GHz non-overlapping channels
CHANNELS_24GHZ = [1, 6, 11]  # Standard non-overlapping set (use 13 if region allows)
CHANNELS_24GHZ_ALL = [1, 6, 11, 13]  # Superset used for neighbour-score pre-compute
# so `optimize_24ghz` can dynamically pick 1/6/13 too
# 5GHz 80MHz block primaries. At 80MHz the four channels in a block (e.g. 149/153/
# 157/161) are the SAME spectrum, so only one AP can occupy a block without overlap.
# Selecting by primary channel alone let three APs be assigned 149, 153 and 157.
BLOCKS_5GHZ_80MHZ: dict[int, tuple[int, ...]] = {
    36: (36, 40, 44, 48),
    52: (52, 56, 60, 64),
    100: (100, 104, 108, 112),
    116: (116, 120, 124, 128),
    132: (132, 136, 140, 144),
    149: (149, 153, 157, 161),
}

# Radio identifiers the controller uses per band. Band MUST be derived from these
# rather than from the channel number: a 6GHz radio commonly sits on a low channel
# number (the U7 Pro XG Wall reports 6e on ch 37) which a `channel > 14` test
# misreads as 5GHz, overwriting the real 5GHz radio entry.
RADIO_ID_BANDS: dict[str, str] = {
    'ng': '2.4GHz',
    'na': '5GHz',
    '6e': '6GHz',
    '6g': '6GHz',
    'wifi2': '6GHz',
    'ax6': '6GHz',
}

NEIGHBOUR_PENALTY_CAP = 35  # Cap on neighbour penalty per channel.
# Rationale: with RSSI_WEIGHT_STRONG=3.0, saturates at ~12
# strong neighbours — prevents neighbour data from overwhelming
# measured utilization (0-100) while still steering away from
# crowded channels. Slightly above DFS penalty (15) so dense
# neighbour congestion outweighs radar-channel avoidance.

SCORE_TIE_24GHZ = 4.0  # score points
# Rationale: utilisation is a live, noisy sample. On 2026-10-29 two `radio auto-channel`
# runs seconds apart produced different plans (Reading 11 -> keep, Kitchen 1 -> 11, ...).
# Two candidate channels whose scores differ by less than this are the same choice as far
# as the data can tell, so the tie goes to the AP's current channel (no churn, no clients
# dropped for a marginal gain) and otherwise to the lower channel number. The "load
# already placed this run" term the score used to carry was a sum of those noisy readings
# and flipped these comparisons; even spread is now enforced by assigning to the channels
# with the fewest radios first, the way `optimize_5ghz` fills 80 MHz blocks.

UTIL_TIE_GAP_24GHZ = 8  # percentage points
# Rationale (same incident): the pick order is "busiest AP first". Sorting on the raw
# percentage made the order itself noise when ten APs sat within 95-86 %: a 1 % wobble
# re-ordered the queue and the greedy pass handed out channels in the new order. APs are
# therefore grouped into ties: walking down the utilisation ranking, an AP joins the
# group above it unless the gap is wider than this, and a group is ordered by name. Ten
# APs within 9 points become one tie and the plan no longer depends on which of them
# happened to read 1 % busier; an AP that really is busier (a gap above 8 points, well
# outside cu_total's run-to-run noise) still picks first. Bucketing to fixed 5-point
# steps was tried first and failed - almost every AP sat within 1 % of a bucket edge.

IOT_CHANNEL_LOCK_FIELD = 'iot_channel_lock'
IOT_CHANNEL_LOCK_API_ERROR = 'api.err.RadioChannelLockedByIot'
# A WLAN with IoT Optimization -> "Lock 2.4 GHz to Channel 6 (All APs)" ticked pins every
# AP's `ng` radio to channel 6 and the controller refuses per-radio channel writes with
# `api.err.RadioChannelLockedByIot` (seen 7/7 on 2026-10-29 before the pre-flight existed).
# Side effect worth knowing: with ten APs on one channel, 2.4 GHz utilisation rose from
# 34-73 % to 83-95 % on every AP within an hour.

VALID_BANDS = ('5ghz', '2.4ghz', 'both')


def normalise_band(band: str) -> str:
    """Lower-case and validate a band argument ('5GHz' -> '5ghz').

    The CLI and MCP compared `band in ('2.4ghz', 'both')` case-sensitively, so a caller
    passing `2.4GHz` got an empty recommendation list reported as "0 changes" instead of
    an error. Accept any casing and reject anything else loudly.

    Raises:
        ValueError: if the band is not one of 5ghz, 2.4ghz or both.
    """
    normalised = str(band).strip().lower()
    if normalised not in VALID_BANDS:
        raise ValueError(f'band must be one of {", ".join(VALID_BANDS)}; got {band!r}')
    return normalised


def iot_channel_locked_wlans(wlans: list[dict]) -> list[dict]:
    """Return the enabled 2.4 GHz WLANs whose IoT Optimization locks the channel.

    Pure function over `rest/wlanconf` records so it can be unit-tested without a
    controller. A WLAN counts when it is enabled, has `iot_channel_lock` set and either
    broadcasts on 2.4 GHz (`wlan_bands` contains '2g' / `wlan_band` == '2g') or does not
    say which band at all.

    Returns:
        One dict per locking WLAN: ``name``, ``wlan_id`` and ``bands``.
    """
    locked: list[dict] = []
    for wlan in wlans or []:
        if not isinstance(wlan, dict) or not wlan.get('enabled', True):
            continue
        if not wlan.get(IOT_CHANNEL_LOCK_FIELD):
            continue
        bands = wlan.get('wlan_bands')
        if not bands and wlan.get('wlan_band'):
            bands = [wlan['wlan_band']]
        bands = list(bands or [])
        if bands and '2g' not in bands:
            continue
        locked.append({'name': wlan.get('name', ''), 'wlan_id': wlan.get('_id'), 'bands': bands})
    return locked


def describe_iot_channel_lock(locked: list[dict]) -> str:
    """One paragraph telling the operator why 2.4 GHz channel writes will be refused."""
    names = ', '.join(repr(w['name']) for w in locked) or 'an SSID'
    return (
        f'The controller will refuse 2.4 GHz channel changes ({IOT_CHANNEL_LOCK_API_ERROR}): '
        f'{names} has IoT Optimization -> "Lock 2.4 GHz to Channel 6 (All APs)" enabled '
        f'({IOT_CHANNEL_LOCK_FIELD}). Untick it under WiFi -> that SSID -> IoT Optimization, '
        'wait for the APs to provision, then re-run. Keeping "Force WiFi 4 Mode" and '
        '"DTIM Interval Lock" is fine; only the channel lock blocks a per-AP plan.'
    )


async def read_iot_channel_locks() -> list[dict]:
    """Read `rest/wlanconf` and return the WLANs that lock the 2.4 GHz channel."""
    async with UniFiClient() as client:
        raw = await client.get(client.build_path('rest/wlanconf'))
    wlans = raw.get('data', raw) if isinstance(raw, dict) else raw
    return iot_channel_locked_wlans(list(wlans or []))


async def unlock_iot_channel(locked: list[dict], dry_run: bool = True) -> list[dict]:
    """Clear `iot_channel_lock` on each WLAN in `locked`, one minimal guarded patch per SSID.

    Goes through :func:`unifi_mapper.analysis.wlan_config.update_wlan_settings`, so only the
    one field is sent (echoing the whole WLAN object once made the controller migrate four
    unrelated security fields) and the write is re-read and verified before it counts.

    Args:
        locked: Output of :func:`iot_channel_locked_wlans` / :func:`read_iot_channel_locks`.
        dry_run: When True, report the intended diff per SSID without writing.

    Returns:
        One ``update_wlan_settings`` result per SSID (``ssid``, ``diff``, ``applied`` and,
        after a write, ``verification``).

    Raises:
        ToolError: from the WLAN helper when an SSID is missing, a write did not land, or
            a guarded field drifted.
    """
    results: list[dict] = []
    for wlan in locked:
        results.append(
            await update_wlan_settings(
                wlan['name'], {IOT_CHANNEL_LOCK_FIELD: False}, dry_run=dry_run
            )
        )
    return results


async def apply_auto_channel(changes: list[dict], unlock: list[dict] | None = None) -> dict:
    """Apply a channel plan, clearing the IoT 2.4 GHz channel lock first when asked.

    One coroutine for both writes keeps the CLI on a single direct write site (the issue
    064 ratchet) and fixes the order: a lock that fails to clear stops the run before any
    radio is touched, so the operator never gets seven refused PUTs after a half-done unlock.

    Args:
        changes: Radio changes for :func:`unifi_mapper.analysis.radio_config.apply_radio_config`.
        unlock: WLANs (from :func:`iot_channel_locked_wlans`) whose channel lock to clear
            first; None or empty to apply the plan as it is.

    Returns:
        ``{'unlocked': [per-SSID results], 'results': [per-radio results]}``.
    """
    unlocked = await unlock_iot_channel(unlock, dry_run=False) if unlock else []
    results = await apply_radio_config(changes, dry_run=False)
    return {'unlocked': unlocked, 'results': results}


def band_for_radio(radio_id: str | None, channel: int | None) -> str:
    """Classify a radio's band from its controller radio id, not its channel number.

    Deriving the band from `channel > 14` misclassifies 6GHz radios, which report low
    channel numbers (a U7 Pro XG Wall's `6e` radio sits on ch 37). When both radios are
    keyed into the same per-AP dict under '5GHz', the 6GHz entry silently overwrites the
    real 5GHz telemetry and any recommendation for `na` is computed from 6GHz data.

    Args:
        radio_id: Controller radio identifier ('ng', 'na', '6e', ...). May be None on
            older controllers, in which case the channel heuristic is used.
        channel: Radio channel, used only as a fallback.

    Returns:
        One of '2.4GHz', '5GHz' or '6GHz'.
    """
    if radio_id:
        band = RADIO_ID_BANDS.get(str(radio_id).lower())
        if band:
            return band
    return '5GHz' if (channel or 0) > 14 else '2.4GHz'


def block_80mhz(channel: int) -> int | None:
    """Return the primary channel identifying the 80MHz block `channel` belongs to.

    Two APs sharing a block occupy identical spectrum regardless of which primary
    channel each is configured with.

    Returns:
        The block's lowest channel (36/52/100/116/132/149), or None when `channel` is
        not part of a known 80MHz block.
    """
    for primary, members in BLOCKS_5GHZ_80MHZ.items():
        if channel in members:
            return primary
    return None


async def analyze_channels() -> dict:
    """Gather current channel state for all APs.

    Returns dict with per-AP radio stats for both bands.
    """
    async with UniFiClient() as client:
        try:
            devices = await client.get_devices()
        except Exception as e:
            raise ToolError(
                message=f'Failed to fetch devices: {e}',
                error_code=ErrorCodes.API_ERROR,
            )
        try:
            rogue_entries = await client.get_rogue_aps()
        except (ToolError, KeyError, TypeError):
            # stat/rogueap may not be available on very old controllers or when
            # no AP has performed a background scan yet. Fall back to empty data
            # so channel optimisation still works using own-AP utilization alone.
            rogue_entries = []

    # Filter rogue entries via the shared helper (exclude own-network and stale)
    all_neighbours = filter_live_rogue_entries(rogue_entries)

    aps = []
    for d in devices:
        if d.get('type') != 'uap':
            continue

        ap_info = {
            'device_id': d['_id'],
            'name': d.get('name', 'Unknown'),
            'mac': d.get('mac', ''),
            'radios': {},
        }

        for radio in d.get('radio_table_stats', []):
            ch = radio.get('channel', 0)
            band = band_for_radio(radio.get('radio') or radio.get('name'), ch)
            ap_info['radios'][band] = {
                'channel': ch,
                'utilization': radio.get('cu_total', 0),
                'self_rx': radio.get('cu_self_rx', 0),
                'self_tx': radio.get('cu_self_tx', 0),
                'interference': radio.get('cu_total', 0)
                - radio.get('cu_self_rx', 0)
                - radio.get('cu_self_tx', 0),
                'num_sta': radio.get('num_sta', 0),
                'satisfaction': radio.get('satisfaction', -1),
            }

        # Get configured ht from radio_table
        for rt in d.get('radio_table', []):
            rid = rt.get('radio') or rt.get('name')
            band = band_for_radio(rid, rt.get('channel'))
            if band in ap_info['radios']:
                ap_info['radios'][band]['ht'] = rt.get('ht', '20')

        aps.append(ap_info)

    # Build per-band neighbour scores for all candidate channels
    neighbour_scores_5ghz = {
        ch: compute_channel_neighbour_score(all_neighbours, ch, band='na')
        for ch in CHANNELS_5GHZ_ALL
    }
    neighbour_scores_24ghz = {
        ch: compute_channel_neighbour_score(all_neighbours, ch, band='ng')
        for ch in CHANNELS_24GHZ_ALL
    }

    return {
        'timestamp': datetime.now().isoformat(),
        'aps': aps,
        'neighbour_scores': {
            '5ghz': neighbour_scores_5ghz,
            '24ghz': neighbour_scores_24ghz,
        },
    }


def optimize_5ghz(aps: list[dict], neighbour_data: dict | None = None) -> list[dict]:
    """Calculate optimal 5GHz channel assignments weighted by measured utilization.

    Strategy: APs with highest utilization get first pick of the cleanest channels.
    Channel scores are based on measured utilization data from APs currently on that
    channel, plus a DFS penalty for radar-prone channels.
    """
    # Get current 5GHz state
    ap_5ghz = []
    for ap in aps:
        radio = ap['radios'].get('5GHz')
        if radio:
            ap_5ghz.append(
                {
                    'device_id': ap['device_id'],
                    'name': ap['name'],
                    'current_channel': radio['channel'],
                    'utilization': radio['utilization'],
                    'interference': radio['interference'],
                    'num_sta': radio['num_sta'],
                }
            )

    if not ap_5ghz:
        return []

    # Build map of channel -> measured utilization from current assignments
    channel_utilization: dict[int, int] = {}
    for ap in ap_5ghz:
        channel_utilization[ap['current_channel']] = ap['utilization']

    # Sort APs by utilization (worst first — they get first pick)
    ap_5ghz.sort(key=lambda a: -a['utilization'])

    # Score whole 80MHz BLOCKS, not individual primary channels. Reserving primaries
    # only is what allowed 149 + 153 + 157 to be handed out to three APs — identical
    # spectrum under an 80MHz width.
    block_count: dict[int, int] = dict.fromkeys(BLOCKS_5GHZ_80MHZ, 0)
    block_load: dict[int, float] = dict.fromkeys(BLOCKS_5GHZ_80MHZ, 0.0)
    recommendations = []

    def score_parts(primary: int, members: tuple[int, ...]) -> dict:
        measured = sum(channel_utilization.get(ch, 0) for ch in members)
        dfs_penalty = 15 if primary in (52, 100, 116, 132) else 0
        neighbour_penalty = 0.0
        if neighbour_data:
            per_member = [float(neighbour_data.get(ch, 0.0)) for ch in members]
            neighbour_penalty = min(
                sum(per_member) / len(per_member) if per_member else 0.0,
                NEIGHBOUR_PENALTY_CAP,
            )
        return {
            'measured_util': measured,
            'dfs_penalty': dfs_penalty,
            'neighbour_penalty': round(neighbour_penalty, 1),
            'score': round(measured + dfs_penalty + neighbour_penalty, 1),
        }

    def score_block(primary: int, members: tuple[int, ...]) -> float:
        return score_parts(primary, members)['score']

    for ap in ap_5ghz:
        current = ap['current_channel']

        # Fewest occupants first, then cheapest. Sorting on score alone made every AP
        # past the sixth pile onto the single cleanest block (ten APs, six blocks, and
        # ch116 was handed out five times).
        best_primary, best_members = min(
            BLOCKS_5GHZ_80MHZ.items(),
            key=lambda item: (
                block_count[item[0]],
                score_block(item[0], item[1]) + block_load[item[0]],
            ),
        )

        # Don't churn a radio that is already in the winning block: 44 and 36 are the
        # same spectrum, so moving 44 -> 36 buys nothing and drops clients.
        best_ch = current if current in best_members else best_primary

        # Rationale: every block as the AP saw it at pick time, before this pick is
        # committed, so the reader can check the choice against the alternatives.
        candidates = []
        for primary, members in BLOCKS_5GHZ_80MHZ.items():
            parts = score_parts(primary, members)
            candidates.append(
                {
                    'block': f'{members[0]}-{members[-1]}',
                    'primary': primary,
                    'occupants': block_count[primary],
                    'assigned_load': round(block_load[primary], 1),
                    'total': round(parts['score'] + block_load[primary], 1),
                    'chosen': primary == best_primary,
                    **parts,
                }
            )
        chosen = next(c for c in candidates if c['chosen'])
        summary = _summarise_5ghz_choice(current, best_ch, chosen, candidates)

        block_count[best_primary] += 1
        block_load[best_primary] += float(ap['utilization'])
        recommendations.append(
            {
                'device_id': ap['device_id'],
                'name': ap['name'],
                'current_channel': current,
                'recommended_channel': best_ch,
                'current_utilization': ap['utilization'],
                'change_needed': current != best_ch,
                'rationale': {
                    'summary': summary,
                    'kept_current': current == best_ch,
                    'candidates': candidates,
                },
            }
        )

    return recommendations


def _summarise_5ghz_choice(
    current: int, best_ch: int, chosen: dict, candidates: list[dict]
) -> str:
    """One line a human can check: why this block, and what it beat."""
    parts = [f'measured {chosen["measured_util"]}%']
    if chosen['dfs_penalty']:
        parts.append(f'DFS +{chosen["dfs_penalty"]}')
    if chosen['neighbour_penalty']:
        parts.append(f'neighbours +{chosen["neighbour_penalty"]}')
    if chosen['assigned_load']:
        parts.append(f'load already placed +{chosen["assigned_load"]}')
    basis = ', '.join(parts)

    rivals = sorted(
        (c for c in candidates if not c['chosen']),
        key=lambda c: (c['occupants'], c['total']),
    )[:2]

    def _rival(c: dict) -> str:
        text = f'{c["block"]} {c["total"]}'
        if c['occupants']:
            plural = 's' if c['occupants'] != 1 else ''
            text += f' ({c["occupants"]} AP{plural} already)'
        return text

    rival_text = '; '.join(_rival(c) for c in rivals)

    if current == best_ch:
        head = (
            f'stay on ch {current}: block {chosen["block"]} is the emptiest/cheapest '
            f'at {chosen["total"]}'
        )
    else:
        head = (
            f'ch {best_ch}: block {chosen["block"]} is the emptiest/cheapest at {chosen["total"]}'
        )
    return f'{head} ({basis}); next best {rival_text}'


def optimize_24ghz(aps: list[dict], neighbour_data: dict | None = None) -> list[dict]:
    """Calculate optimal 2.4GHz channel assignments weighted by utilization.

    Strategy: distribute APs across channels 1, 6, 11/13 using measured utilization.
    APs on the most congested channels get moved to the least-loaded channel,
    while maintaining even AP count per channel (max difference of 1).
    """
    ap_24ghz = []
    for ap in aps:
        radio = ap['radios'].get('2.4GHz')
        if radio:
            ap_24ghz.append(
                {
                    'device_id': ap['device_id'],
                    'name': ap['name'],
                    'current_channel': radio['channel'],
                    'utilization': radio['utilization'],
                    'interference': radio['interference'],
                    'num_sta': radio['num_sta'],
                }
            )

    if not ap_24ghz:
        return []

    # Detect available channels from current usage
    uses_ch13 = any(a['current_channel'] == 13 for a in ap_24ghz)
    channels = [1, 6, 13] if uses_ch13 else CHANNELS_24GHZ

    basis = scoring_basis_24ghz(ap_24ghz, channels, neighbour_data)
    avg_util = {ch: basis[ch]['measured_util'] or 0.0 for ch in channels}
    neighbour_penalty = {ch: basis[ch]['neighbour_penalty'] for ch in channels}

    # Busiest AP picks first, but APs within the noise band of each other are a tie
    # ordered by name (see UTIL_TIE_GAP_24GHZ), so a 1-2 % wobble between two runs
    # cannot reorder the queue - and therefore cannot change the plan.
    ap_24ghz = pick_order_24ghz(ap_24ghz)

    # Target: even distribution with max N APs per channel
    max_per_channel = -(-len(ap_24ghz) // len(channels))  # ceiling division
    # Radios committed to each channel by THIS run. Filling the emptiest channels first
    # is what keeps the two busiest APs apart (defect 3: a 37-client and an 18-client AP
    # once shared a channel while a 3-client AP had one to itself) without summing noisy
    # utilisation readings into the score.
    channel_count: dict[int, int] = dict.fromkeys(channels, 0)
    # Longest-processing-time balance by RANK, not by reading: the n-th AP picked adds
    # N-n+1 to its channel, so the channel holding the busiest AP weighs most and the
    # next busy AP is steered elsewhere (defect 3). Ranks come from the tie-group order,
    # so a few percent of noise cannot change them the way raw utilisation sums did.
    rank_load: dict[int, int] = dict.fromkeys(channels, 0)
    total = len(ap_24ghz)
    recommendations = []

    for position, ap in enumerate(ap_24ghz):
        current = ap['current_channel']

        candidates = []
        for ch in channels:
            candidates.append(
                {
                    'channel': ch,
                    'score': round(avg_util[ch] + neighbour_penalty[ch], 1),
                    'measured': basis[ch]['measured'],
                    'measured_util': basis[ch]['measured_util'],
                    'neighbour_penalty': neighbour_penalty[ch],
                    'assigned': channel_count[ch],
                    'rank_load': rank_load[ch],
                    'at_cap': channel_count[ch] >= max_per_channel,
                    'is_current': ch == current,
                    'chosen': False,
                }
            )

        open_candidates = [c for c in candidates if not c['at_cap']] or candidates
        fewest = min(c['assigned'] for c in open_candidates)
        pool = [c for c in open_candidates if c['assigned'] == fewest]
        # Lowest score wins within the emptiest channels. Scores within SCORE_TIE_24GHZ
        # are one choice as far as the data can tell; the tie then goes to the current
        # channel, else to the channel carrying the lighter rank load, else to the lower
        # channel number — deterministic and independent of input order.
        best = min(pool, key=lambda c: (c['score'], not c['is_current'], c['channel']))
        equivalents = [c for c in pool if c['score'] - best['score'] <= SCORE_TIE_24GHZ]
        tie_rule = None
        current_candidate = next((c for c in equivalents if c['is_current']), None)
        if current_candidate is not None:
            chosen = current_candidate
            tie_rule = 'current channel kept'
        else:
            lightest_load = min(c['rank_load'] for c in equivalents)
            lightest = [c for c in equivalents if c['rank_load'] == lightest_load]
            chosen = min(lightest, key=lambda c: c['channel'])
            if len(lightest) < len(equivalents):
                tie_rule = 'lighter load already placed'
            elif len(equivalents) > 1:
                tie_rule = 'lower channel number'
        within_tolerance = chosen is not best
        chosen['chosen'] = True
        best_ch = chosen['channel']

        channel_count[best_ch] += 1
        rank_load[best_ch] += total - position
        recommendations.append(
            {
                'device_id': ap['device_id'],
                'name': ap['name'],
                'current_channel': current,
                'recommended_channel': best_ch,
                'current_utilization': ap['utilization'],
                'change_needed': current != best_ch,
                'rationale': {
                    'summary': _summarise_24ghz_choice(
                        current, chosen, best, candidates, pool, within_tolerance, tie_rule
                    ),
                    'kept_current': current == best_ch,
                    'within_tolerance': within_tolerance,
                    'tie_rule': tie_rule,
                    'score_tie': SCORE_TIE_24GHZ,
                    'candidates': candidates,
                },
            }
        )

    return recommendations


def pick_order_24ghz(ap_24ghz: list[dict], tie_gap: int = UTIL_TIE_GAP_24GHZ) -> list[dict]:
    """Order APs busiest-first, treating utilisations within `tie_gap` of each other as ties.

    Walk the APs in descending utilisation; an AP joins the tie group above it when the gap
    to the previous AP is at most `tie_gap` points, otherwise it starts a new group. Each
    group is then ordered by name. The result is reproducible under the few-percent
    run-to-run noise of `cu_total`, which a raw sort (or fixed buckets) was not.
    """
    by_util = sorted(ap_24ghz, key=lambda a: (-int(a['utilization']), a['name']))
    groups: list[list[dict]] = []
    for ap in by_util:
        if groups and int(groups[-1][-1]['utilization']) - int(ap['utilization']) <= tie_gap:
            groups[-1].append(ap)
        else:
            groups.append([ap])
    ordered: list[dict] = []
    for group in groups:
        ordered.extend(sorted(group, key=lambda a: a['name']))
    return ordered


def scoring_basis_24ghz(
    ap_24ghz: list[dict], channels: list[int], neighbour_data: dict | None = None
) -> dict[int, dict]:
    """Per-channel inputs the 2.4 GHz scoring uses, kept so the CLI can print them.

    `measured_util` is the mean `cu_total` of the APs currently on that channel — it is
    None when no AP is there, because nothing has measured that channel. That is the
    blind spot of a one-channel network: after an IoT channel lock every AP sits on 6,
    so 1 and 11 look free and only the neighbour scan says anything about them. The
    first run after unlocking is therefore an estimate; the next run, with APs spread
    out, is the measured one.

    Returns:
        ``{channel: {measured, measured_util, occupants_now, neighbour_score,
        neighbour_penalty}}``.
    """
    channel_util: dict[int, list[int]] = {ch: [] for ch in channels}
    for ap in ap_24ghz:
        ch = ap['current_channel']
        # Map non-standard channels to nearest non-overlapping
        target = ch if ch in channels else min(channels, key=lambda c: abs(c - ch))
        channel_util[target].append(int(ap['utilization']))

    basis: dict[int, dict] = {}
    for ch in channels:
        utils = channel_util[ch]
        raw_neighbour = float(neighbour_data.get(ch, 0.0)) if neighbour_data else 0.0
        basis[ch] = {
            'measured': bool(utils),
            'measured_util': round(sum(utils) / len(utils), 1) if utils else None,
            'occupants_now': len(utils),
            'neighbour_score': round(raw_neighbour, 1),
            'neighbour_penalty': round(min(raw_neighbour, NEIGHBOUR_PENALTY_CAP), 1),
        }
    return basis


def _describe_24ghz_candidate(c: dict) -> str:
    """'ch 11 = 12.0 (unmeasured - no AP there, neighbours +12.0, 1 placed)' fragment."""
    parts = []
    if c['measured']:
        parts.append(f'measured {c["measured_util"]}%')
    else:
        parts.append('unmeasured - no AP there')
    if c['neighbour_penalty']:
        parts.append(f'neighbours +{c["neighbour_penalty"]}')
    if c['assigned']:
        parts.append(f'{c["assigned"]} placed this run')
    text = f'ch {c["channel"]} = {c["score"]} ({", ".join(parts)})'
    if c['at_cap']:
        text += ' [full]'
    return text


def _summarise_24ghz_choice(
    current: int,
    chosen: dict,
    best: dict,
    candidates: list[dict],
    pool: list[dict],
    within_tolerance: bool,
    tie_rule: str | None,
) -> str:
    """One line a human can check: which filter decided, the winning score, what it beat."""
    others = '; '.join(_describe_24ghz_candidate(c) for c in candidates if c is not chosen)
    emptiest = (
        f'emptiest channel{"s" if len(pool) > 1 else ""} so far '
        f'({", ".join(str(c["channel"]) for c in pool)})'
    )
    keep = chosen['channel'] == current

    if within_tolerance:
        # The strict best lost to a tie rule (current channel / lighter load / lower number).
        head = (
            f'{"stay on" if keep else "move to"} ch {chosen["channel"]}: '
            f'{_describe_24ghz_candidate(chosen)} is within {SCORE_TIE_24GHZ:g} points of '
            f'{_describe_24ghz_candidate(best)} - a tie on this data, {tie_rule}'
        )
        if not keep:
            head += '; vs ' + others
        return head

    if len(pool) == 1:
        why = f'the only {emptiest}'
    else:
        why = f'lowest score among the {emptiest}'
    head = (
        f'stay on ch {current}: {why}, {_describe_24ghz_candidate(chosen)}'
        if keep
        else f'{_describe_24ghz_candidate(chosen)}: {why}'
    )
    return f'{head}; vs {others}'


SCORING_RULES_24GHZ: tuple[str, ...] = (
    'score = measured utilisation of the APs on that channel (mean cu_total) '
    f'+ neighbour congestion (RSSI-weighted, capped at {NEIGHBOUR_PENALTY_CAP})',
    'the busiest AP picks first; APs within '
    f'{UTIL_TIE_GAP_24GHZ} points of each other are a tie ordered by name, so a few '
    'percent of measurement noise cannot reorder the queue or change the plan',
    'each AP goes to one of the channels with the fewest radios assigned so far (even '
    'spread; at most ceil(APs / channels) per channel), and among those the lowest score',
    f'scores within {SCORE_TIE_24GHZ:g} points are a tie: the AP keeps its current channel '
    'if it is one of them, else the channel carrying the lighter load placed so far '
    '(busiest-first rank weights, so the two busiest APs are kept apart), else the lower '
    'channel number (no churn for a gain the data cannot vouch for)',
    'a channel with no AP on it is unmeasured: its score comes from the neighbour '
    'scan alone, so the first plan after a one-channel lock is an estimate - re-run '
    'once the APs have spread out',
)


def generate_report(
    state: dict,
    recommendations_5ghz: list[dict],
    recommendations_24ghz: list[dict],
    iot_channel_locks: list[dict] | None = None,
) -> dict:
    """Generate a structured report with current state, recommendations and rationale.

    Args:
        state: Output of :func:`analyze_channels`.
        recommendations_5ghz: Output of :func:`optimize_5ghz`.
        recommendations_24ghz: Output of :func:`optimize_24ghz`.
        iot_channel_locks: WLANs from :func:`iot_channel_locked_wlans`, when known; a
            non-empty list means the 2.4 GHz part of the plan cannot be applied until
            the lock is removed.
    """
    changes_5 = [r for r in recommendations_5ghz if r['change_needed']]
    changes_24 = [r for r in recommendations_24ghz if r['change_needed']]

    ap_24ghz = [
        {
            'current_channel': ap['radios']['2.4GHz']['channel'],
            'utilization': ap['radios']['2.4GHz']['utilization'],
        }
        for ap in state['aps']
        if ap['radios'].get('2.4GHz')
    ]
    uses_ch13 = any(a['current_channel'] == 13 for a in ap_24ghz)
    channels = [1, 6, 13] if uses_ch13 else CHANNELS_24GHZ
    neighbour_24 = (state.get('neighbour_scores') or {}).get('24ghz')

    report = {
        'timestamp': state['timestamp'],
        'summary': {
            'aps_analyzed': len(state['aps']),
            'changes_5ghz': len(changes_5),
            'changes_24ghz': len(changes_24),
            'total_changes': len(changes_5) + len(changes_24),
        },
        'recommendations_5ghz': recommendations_5ghz,
        'recommendations_24ghz': recommendations_24ghz,
        'scoring_basis_24ghz': (
            scoring_basis_24ghz(ap_24ghz, channels, neighbour_24) if ap_24ghz else {}
        ),
        'scoring_rules_24ghz': list(SCORING_RULES_24GHZ),
    }
    if iot_channel_locks is not None:
        report['iot_channel_locks'] = iot_channel_locks
        if iot_channel_locks and changes_24:
            report['warnings'] = [describe_iot_channel_lock(iot_channel_locks)]
    return report


def _why(rec: dict) -> str:
    """The rationale summary of a recommendation, or '' for pre-rationale callers."""
    return str((rec.get('rationale') or {}).get('summary', ''))


def format_report_table(report: dict) -> str:
    """Format report as a rich-compatible table string for terminal display."""
    lines = []
    lines.append(f'📶 Channel Optimisation Report — {report["timestamp"]}')
    lines.append(
        f'   APs: {report["summary"]["aps_analyzed"]} | '
        f'5GHz changes: {report["summary"]["changes_5ghz"]} | '
        f'2.4GHz changes: {report["summary"]["changes_24ghz"]}'
    )
    lines.append('')

    # 5GHz table
    lines.append('5GHz Recommendations:')
    lines.append(f'  {"AP":<22} {"Current":<10} {"Recommended":<13} {"Util":<6} {"Action"}')
    lines.append(f'  {"-" * 22} {"-" * 10} {"-" * 13} {"-" * 6} {"-" * 10}')
    for r in report['recommendations_5ghz']:
        action = 'CHANGE' if r['change_needed'] else 'keep'
        lines.append(
            f'  {r["name"]:<22} ch {r["current_channel"]:<6} ch {r["recommended_channel"]:<9} '
            f'{r["current_utilization"]:>3}%   {action}'
        )
        if _why(r):
            lines.append(f'      why: {_why(r)}')

    lines.append('')

    # 2.4GHz table
    lines.append('2.4GHz Recommendations:')
    lines.append(f'  {"AP":<22} {"Current":<10} {"Recommended":<13} {"Util":<6} {"Action"}')
    lines.append(f'  {"-" * 22} {"-" * 10} {"-" * 13} {"-" * 6} {"-" * 10}')
    for r in report['recommendations_24ghz']:
        action = 'CHANGE' if r['change_needed'] else 'keep'
        lines.append(
            f'  {r["name"]:<22} ch {r["current_channel"]:<6} ch {r["recommended_channel"]:<9} '
            f'{r["current_utilization"]:>3}%   {action}'
        )
        if _why(r):
            lines.append(f'      why: {_why(r)}')

    for warning in report.get('warnings', []):
        lines.append('')
        lines.append(f'WARNING: {warning}')

    return '\n'.join(lines)


def format_report_markdown(report: dict) -> str:
    """Format report as markdown for file output."""
    lines = []
    lines.append('# Channel Optimisation Report')
    lines.append(f'\n**Generated:** {report["timestamp"]}')
    lines.append('\n## Summary\n')
    lines.append(f'- APs analyzed: {report["summary"]["aps_analyzed"]}')
    lines.append(f'- 5GHz channel changes: {report["summary"]["changes_5ghz"]}')
    lines.append(f'- 2.4GHz channel changes: {report["summary"]["changes_24ghz"]}')

    for warning in report.get('warnings', []):
        lines.append(f'\n> ⚠️ {warning}')

    lines.append('\n## 5GHz Channel Plan\n')
    lines.append('| AP | Current | Recommended | Utilization | Action | Why |')
    lines.append('|---|---|---|---|---|---|')
    for r in report['recommendations_5ghz']:
        action = '⚡ CHANGE' if r['change_needed'] else '✅ Keep'
        lines.append(
            f'| {r["name"]} | Ch {r["current_channel"]} | Ch {r["recommended_channel"]} | '
            f'{r["current_utilization"]}% | {action} | {_why(r)} |'
        )

    lines.append('\n## 2.4GHz Channel Plan\n')
    lines.append('| AP | Current | Recommended | Utilization | Action | Why |')
    lines.append('|---|---|---|---|---|---|')
    for r in report['recommendations_24ghz']:
        action = '⚡ CHANGE' if r['change_needed'] else '✅ Keep'
        lines.append(
            f'| {r["name"]} | Ch {r["current_channel"]} | Ch {r["recommended_channel"]} | '
            f'{r["current_utilization"]}% | {action} | {_why(r)} |'
        )

    basis = report.get('scoring_basis_24ghz') or {}
    if basis:
        lines.append('\n## 2.4GHz Scoring Basis\n')
        lines.append(
            '| Channel | APs on it now | Measured utilization | Neighbour score | Penalty used |'
        )
        lines.append('|---|---|---|---|---|')
        for ch in sorted(basis):
            b = basis[ch]
            measured = f'{b["measured_util"]}%' if b['measured'] else 'unmeasured (no AP there)'
            lines.append(
                f'| {ch} | {b["occupants_now"]} | {measured} | {b["neighbour_score"]} | '
                f'{b["neighbour_penalty"]} |'
            )
        lines.append('')
        for rule in report.get('scoring_rules_24ghz', []):
            lines.append(f'- {rule}')

    return '\n'.join(lines)


# ─── MCP Tool Handlers ────────────────────────────────────────────────────────


async def optimize_radio_channels_mcp(band: str = 'both') -> dict:
    """Auto-optimise Wi-Fi channel assignments based on utilization data.

    When to use this tool:
    - When users report slow Wi-Fi or interference
    - After adding new APs to the network
    - During periodic network maintenance
    - When channel utilization is high on specific APs

    Args:
        band: Band to optimise - '5ghz', '2.4ghz', or 'both' (default); any casing.

    Returns:
        Report with current state, recommended channel changes, a per-recommendation
        ``rationale`` (summary + the candidate scores it beat), the 2.4 GHz scoring
        basis, and ``iot_channel_locks`` naming any SSID whose IoT Optimization pins the
        2.4 GHz channel (the plan cannot be applied while one exists).

    Raises:
        ToolError: if ``band`` is not 5ghz, 2.4ghz or both.
    """
    try:
        band = normalise_band(band)
    except ValueError as e:
        raise ToolError(message=str(e), error_code=ErrorCodes.CONFIG_INVALID) from e
    state = await analyze_channels()
    aps = state['aps']
    nb = state.get('neighbour_scores', {})
    rec_5 = optimize_5ghz(aps, neighbour_data=nb.get('5ghz')) if band in ('5ghz', 'both') else []
    rec_24 = (
        optimize_24ghz(aps, neighbour_data=nb.get('24ghz')) if band in ('2.4ghz', 'both') else []
    )
    locks: list[dict] | None = None
    if rec_24:
        try:
            locks = await read_iot_channel_locks()
        except Exception:  # noqa: BLE001 - the lock check is advisory; the plan still stands
            locks = None
    return generate_report(state, rec_5, rec_24, iot_channel_locks=locks)


async def get_radio_channel_report_mcp() -> str:
    """Generate a channel utilization report in markdown format.

    When to use this tool:
    - To assess current Wi-Fi channel health
    - Before and after channel changes for comparison
    - When investigating Wi-Fi performance issues

    Returns:
        Markdown-formatted channel report
    """
    state = await analyze_channels()
    aps = state['aps']
    nb = state.get('neighbour_scores', {})
    rec_5 = optimize_5ghz(aps, neighbour_data=nb.get('5ghz'))
    rec_24 = optimize_24ghz(aps, neighbour_data=nb.get('24ghz'))
    report = generate_report(state, rec_5, rec_24)
    return format_report_markdown(report)
