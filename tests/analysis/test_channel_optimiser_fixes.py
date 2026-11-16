"""Tests for channel optimiser correctness defects found during the 2026-08-03 radio work.

Three defects were found by comparing a `radio auto-channel` dry run against the
controller's real state:

1. Band was derived from channel number (`ch > 14 -> 5GHz`), so a tri-band AP's 6 GHz
   radio (U7 Pro XG Wall, `6e` on ch 37) was classified as 5 GHz and **overwrote** the
   real 5 GHz entry in the per-AP dict. The reported "Office 5 GHz, 2% util" was actually
   6 GHz telemetry, and the resulting `na` recommendation was computed from the wrong radio.

2. `optimize_5ghz` de-duplicated *primary channels* but not 80 MHz *blocks*, so it
   proposed 149 + 153 + 157 for three APs — all inside the single 149-161 block, i.e.
   fully overlapping spectrum. That was worse than the state it replaced.

3. `optimize_24ghz` scored channels from a static pre-computed average, so the channel a
   busy AP had just been assigned did not get more expensive. It put the two busiest APs
   (37 and 18 clients) on the same channel while a 3-client AP got one to itself.

Four more were found on 2026-10-29, when an SSID's IoT Optimization had locked every AP to
2.4 GHz channel 6 and `radio auto-channel` was run against it:

4. Two dry runs seconds apart produced different plans. All ten APs sat on channel 6 within
   95-86 % utilisation; the "busiest first" sort re-ordered them on a 1-2 % wobble and the
   greedy pass handed out 1/11 in the new order (Reading 11 -> keep, Kitchen 1 -> 11, ...).
5. `--apply` sent seven PUTs that the controller refused with
   `api.err.RadioChannelLockedByIot`, with only the raw JSON to explain why. The lock is a
   WLAN field (`iot_channel_lock`) that can be read before writing anything.
6. The MCP tool reported "0 changes" for `band='2.4GHz'`: the band check was case-sensitive
   and silently skipped the band.
7. The plan said CHANGE/keep with no reason. With channels 1 and 11 unmeasured (no AP on
   them) the whole plan rested on the neighbour scan, and nothing in the output said so.
"""

from __future__ import annotations

import pytest
from unifi_mapper.analysis import channel_optimiser
from unifi_mapper.analysis.channel_optimiser import (
    SCORE_TIE_24GHZ,
    band_for_radio,
    block_80mhz,
    describe_iot_channel_lock,
    format_report_markdown,
    format_report_table,
    generate_report,
    iot_channel_locked_wlans,
    normalise_band,
    optimize_5ghz,
    optimize_24ghz,
    pick_order_24ghz,
    scoring_basis_24ghz,
)
from unifi_mapper.analysis.radio_config import describe_apply_error


def _ap(
    name: str,
    *,
    ch_24: int | None = None,
    util_24: int = 0,
    sta_24: int = 0,
    ch_5: int | None = None,
    util_5: int = 0,
    sta_5: int = 0,
) -> dict:
    radios: dict[str, dict] = {}
    if ch_24 is not None:
        radios['2.4GHz'] = {
            'channel': ch_24,
            'utilization': util_24,
            'interference': 0,
            'num_sta': sta_24,
            'ht': '20',
        }
    if ch_5 is not None:
        radios['5GHz'] = {
            'channel': ch_5,
            'utilization': util_5,
            'interference': 0,
            'num_sta': sta_5,
            'ht': '80',
        }
    return {'device_id': f'id-{name}', 'name': name, 'mac': f'mac-{name}', 'radios': radios}


# ─── Defect 1: band classification ───────────────────────────────────────────


def test_band_for_radio_maps_6ghz_radio_id_not_channel_number() -> None:
    """A 6 GHz radio on ch 37 must not be called 5 GHz just because 37 > 14."""
    assert band_for_radio('6e', 37) == '6GHz'
    assert band_for_radio('na', 36) == '5GHz'
    assert band_for_radio('ng', 11) == '2.4GHz'


def test_band_for_radio_falls_back_to_channel_when_radio_id_missing() -> None:
    """Older controllers may omit the radio id; the channel heuristic still applies."""
    assert band_for_radio(None, 36) == '5GHz'
    assert band_for_radio(None, 6) == '2.4GHz'


def test_band_for_radio_handles_6ghz_aliases() -> None:
    assert band_for_radio('wifi2', 37) == '6GHz'
    assert band_for_radio('6g', 37) == '6GHz'


# ─── Defect 2: 80 MHz block collisions ───────────────────────────────────────


def test_block_80mhz_groups_all_four_primaries_of_a_block() -> None:
    """149/153/157/161 are one 80 MHz block, not four independent choices."""
    assert block_80mhz(149) == block_80mhz(153) == block_80mhz(157) == block_80mhz(161)
    assert block_80mhz(36) == block_80mhz(48)
    assert block_80mhz(36) != block_80mhz(52)


def test_optimize_5ghz_never_puts_two_aps_in_the_same_80mhz_block() -> None:
    """The exact regression: three APs were assigned 149, 153 and 157."""
    aps = [
        _ap('busy', ch_5=100, util_5=70, sta_5=1),
        _ap('mid', ch_5=161, util_5=19, sta_5=7),
        _ap('quiet', ch_5=60, util_5=16, sta_5=7),
        _ap('idle', ch_5=64, util_5=11, sta_5=1),
        _ap('spare', ch_5=36, util_5=2, sta_5=1),
    ]

    recs = optimize_5ghz(aps)

    blocks = [block_80mhz(r['recommended_channel']) for r in recs]
    assert len(blocks) == len(set(blocks)), f'overlapping 80MHz blocks assigned: {recs}'


def test_optimize_5ghz_keeps_current_primary_when_block_is_already_correct() -> None:
    """Avoid pointless re-tuning: 44 and 36 are the same block, so don't move 44 -> 36.

    The AP already sits in the winning block, so the only change on offer is a
    same-spectrum primary shuffle that would drop clients for no gain.
    """
    aps = [_ap('only', ch_5=44, util_5=5, sta_5=2)]
    # Make the only other non-DFS block (149-161) expensive so 36-48 wins outright.
    crowded_elsewhere = dict.fromkeys((149, 153, 157, 161), 40.0)

    recs = optimize_5ghz(aps, neighbour_data=crowded_elsewhere)

    assert recs[0]['recommended_channel'] == 44
    assert recs[0]['change_needed'] is False


def test_optimize_5ghz_degrades_gracefully_when_aps_exceed_blocks() -> None:
    """More APs than 80 MHz blocks must still return one recommendation per AP."""
    aps = [_ap(f'ap{i}', ch_5=36, util_5=i) for i in range(9)]

    recs = optimize_5ghz(aps)

    assert len(recs) == 9
    assert all(r['recommended_channel'] for r in recs)


def test_optimize_5ghz_spreads_excess_aps_evenly_across_blocks() -> None:
    """Live regression: with 10 APs and 6 blocks, ch116 was assigned five times.

    Sorting candidate blocks by score alone meant every AP past the sixth chose the
    same cheapest block.
    """
    aps = [_ap(f'ap{i}', ch_5=36, util_5=5) for i in range(10)]

    recs = optimize_5ghz(aps)

    counts: dict[int | None, int] = {}
    for r in recs:
        block = block_80mhz(r['recommended_channel'])
        counts[block] = counts.get(block, 0) + 1

    assert len(counts) == 6, f'expected all six blocks in use, got {counts}'
    assert max(counts.values()) <= 2, f'block over-subscribed: {counts}'


def test_optimize_5ghz_ignores_aps_with_no_5ghz_radio() -> None:
    aps = [_ap('two-four-only', ch_24=6, util_24=50)]
    assert optimize_5ghz(aps) == []


# ─── Defect 3: load-blind 2.4 GHz pairing ────────────────────────────────────


def test_optimize_24ghz_does_not_pair_the_two_busiest_aps() -> None:
    """The regression: the 78%- and 70%-utilised APs were both sent to channel 6."""
    aps = [
        _ap('busiest', ch_24=11, util_24=78, sta_24=37),
        _ap('second', ch_24=11, util_24=70, sta_24=18),
        _ap('third', ch_24=1, util_24=69, sta_24=4),
        _ap('fourth', ch_24=11, util_24=67, sta_24=0),
        _ap('fifth', ch_24=6, util_24=66, sta_24=3),
    ]

    recs = optimize_24ghz(aps)
    by_name = {r['name']: r['recommended_channel'] for r in recs}

    assert by_name['busiest'] != by_name['second'], f'two busiest APs share a channel: {by_name}'


def test_optimize_24ghz_still_uses_only_non_overlapping_channels() -> None:
    aps = [_ap(f'ap{i}', ch_24=1, util_24=10 * i, sta_24=i) for i in range(6)]

    recs = optimize_24ghz(aps)

    assert {r['recommended_channel'] for r in recs} <= {1, 6, 11}


def test_optimize_24ghz_distributes_evenly() -> None:
    """Six APs over three channels should be 2/2/2, not 4/1/1."""
    aps = [_ap(f'ap{i}', ch_24=1, util_24=50, sta_24=5) for i in range(6)]

    recs = optimize_24ghz(aps)

    counts: dict[int, int] = {}
    for r in recs:
        counts[r['recommended_channel']] = counts.get(r['recommended_channel'], 0) + 1
    assert max(counts.values()) - min(counts.values()) <= 1


def test_optimize_24ghz_prefers_cleanest_channel_for_busiest_ap() -> None:
    """Neighbour congestion measured on 2026-08-03: ch1=165, ch6=113, ch11=52."""
    aps = [
        _ap('busiest', ch_24=1, util_24=80, sta_24=35),
        _ap('quiet', ch_24=6, util_24=5, sta_24=1),
    ]

    recs = optimize_24ghz(aps, neighbour_data={1: 165.0, 6: 113.5, 11: 52.5})
    by_name = {r['name']: r['recommended_channel'] for r in recs}

    assert by_name['busiest'] == 11


# ─── Defect 4: the plan changed between two runs seconds apart ─────────────────


def _locked_to_six(utils: list[int], names: list[str] | None = None) -> list[dict]:
    """Ten APs all on channel 6 — the state an IoT channel lock leaves behind."""
    names = names or [f'ap{i:02d}' for i in range(len(utils))]
    return [_ap(n, ch_24=6, util_24=u, sta_24=3) for n, u in zip(names, utils, strict=True)]


def _plan(recs: list[dict]) -> dict[str, int]:
    return {r['name']: r['recommended_channel'] for r in recs}


def test_optimize_24ghz_plan_survives_a_utilisation_wobble() -> None:
    """The live regression: ten APs within 95-86 % read 1-2 % differently each second.

    Fixed 5-point buckets were the first attempt and still produced 17 distinct plans in
    20 wobbled runs - almost every AP sat within 1 % of a bucket edge. The tie-group order
    must give ONE plan for any +-2 % perturbation of these readings.
    """
    import random

    neighbours = {1: 12.0, 6: 30.0, 11: 18.0}
    live = [95, 94, 94, 93, 92, 89, 88, 88, 88, 86]  # 2026-10-29 13:21, all on channel 6
    rng = random.Random(2026_10_29)

    plans = set()
    for _ in range(40):
        wobbled = [u + rng.choice([-2, -1, 0, 1, 2]) for u in live]
        plan = _plan(optimize_24ghz(_locked_to_six(wobbled), neighbours))
        plans.add(tuple(sorted(plan.items())))

    assert len(plans) == 1, f'{len(plans)} distinct plans from noise alone'


def _flat(name: str, util: int) -> dict:
    """The per-radio record `optimize_24ghz` builds before ordering."""
    return {'device_id': f'id-{name}', 'name': name, 'current_channel': 6, 'utilization': util}


def test_pick_order_24ghz_groups_ties_and_keeps_a_clear_leader_first() -> None:
    aps = [
        _flat('zeta', 60),
        _flat('alpha', 58),  # within 8 of zeta: same tie, alphabetical
        _flat('mid', 40),  # gap 18: new group
        _flat('busiest', 90),  # gap 30 above zeta: its own group, first
    ]

    assert [a['name'] for a in pick_order_24ghz(aps)] == ['busiest', 'alpha', 'zeta', 'mid']


def test_pick_order_24ghz_chains_small_gaps_into_one_tie() -> None:
    """95, 93, 91, ... 77 step by 2: no single gap exceeds the band, so it is one tie."""
    aps = [_flat(f'ap{i}', 95 - 2 * i) for i in range(10)]
    shuffled = list(reversed(aps))

    assert [a['name'] for a in pick_order_24ghz(shuffled)] == [f'ap{i}' for i in range(10)]


def test_optimize_24ghz_is_deterministic_for_identical_input() -> None:
    aps = _locked_to_six([90] * 10)
    assert _plan(optimize_24ghz(aps)) == _plan(optimize_24ghz(aps))


def test_optimize_24ghz_breaks_exact_ties_by_name_not_by_input_order() -> None:
    """Shuffling the AP list must not shuffle the plan."""
    aps = _locked_to_six([90] * 6, names=['f', 'e', 'd', 'c', 'b', 'a'])
    reordered = list(reversed(aps))

    assert _plan(optimize_24ghz(aps)) == _plan(optimize_24ghz(reordered))


def test_optimize_24ghz_keeps_the_current_channel_when_scores_are_a_tie() -> None:
    """40/38/36 on 1/6/11 differ by less than the noise band: nobody moves."""
    aps = [
        _ap('a', ch_24=1, util_24=40, sta_24=5),
        _ap('b', ch_24=6, util_24=38, sta_24=5),
        _ap('c', ch_24=11, util_24=36, sta_24=5),
    ]

    recs = optimize_24ghz(aps)

    assert all(not r['change_needed'] for r in recs), _plan(recs)
    assert all(r['rationale']['kept_current'] for r in recs)
    assert any(r['rationale']['within_tolerance'] for r in recs)


def test_optimize_24ghz_still_moves_when_the_gain_is_clear() -> None:
    aps = _locked_to_six([95, 90, 85])
    recs = optimize_24ghz(aps, neighbour_data={1: 5.0, 6: 5.0, 11: 5.0})

    moved = [r for r in recs if r['change_needed']]
    assert len(moved) == 2, _plan(recs)
    assert {r['recommended_channel'] for r in recs} == {1, 6, 11}
    for r in moved:
        gain = r['rationale']['candidates']
        current = next(c for c in gain if c['is_current'])['score']
        chosen = next(c for c in gain if c['chosen'])['score']
        assert current - chosen > SCORE_TIE_24GHZ


def test_optimize_24ghz_fills_the_emptiest_channel_before_the_cheapest() -> None:
    """Count balancing replaced the noisy load term: the second pick never joins the first."""
    aps = _locked_to_six([95, 94])
    recs = optimize_24ghz(aps, neighbour_data={1: 2.0, 6: 50.0, 11: 30.0})

    assert len({r['recommended_channel'] for r in recs}) == 2, _plan(recs)
    second = recs[1]
    assert 'emptiest channel' in second['rationale']['summary']


def test_optimize_24ghz_rank_load_keeps_the_two_busiest_apart_in_round_two() -> None:
    """Six equivalent APs, two per channel: the 1st and 4th picks must not share a channel.

    With counts level after round one, the tie among equal scores goes to the channel
    carrying the lighter rank load, i.e. away from the busiest AP placed in round one.
    """
    aps = _locked_to_six([90] * 6, names=['a', 'b', 'c', 'd', 'e', 'f'])
    recs = optimize_24ghz(aps, neighbour_data={1: 5.0, 6: 5.0, 11: 5.0})
    plan = _plan(recs)

    counts: dict[int, int] = {}
    for ch in plan.values():
        counts[ch] = counts.get(ch, 0) + 1
    assert counts == {1: 2, 6: 2, 11: 2}, plan
    assert plan['a'] != plan['d'], plan  # round-two leader avoids round-one leader
    round_two = [r for r in recs if r['name'] in 'def' and r['rationale']['within_tolerance']]
    assert any(r['rationale']['tie_rule'] == 'lighter load already placed' for r in round_two)


# ─── Defect 7: no rationale ───────────────────────────────────────────────────


def test_optimize_24ghz_rationale_lists_every_candidate_with_its_score_parts() -> None:
    aps = _locked_to_six([90, 80])
    recs = optimize_24ghz(aps, neighbour_data={1: 10.0, 6: 20.0, 11: 40.0})

    for r in recs:
        rationale = r['rationale']
        assert set(rationale) >= {'summary', 'kept_current', 'within_tolerance', 'candidates'}
        channels = [c['channel'] for c in rationale['candidates']]
        assert channels == [1, 6, 11]
        [chosen] = [c for c in rationale['candidates'] if c['chosen']]
        assert chosen['channel'] == r['recommended_channel']
        for c in rationale['candidates']:
            assert set(c) >= {
                'score',
                'measured',
                'measured_util',
                'neighbour_penalty',
                'assigned',
                'rank_load',
                'at_cap',
                'is_current',
            }


def test_optimize_24ghz_rationale_calls_out_unmeasured_channels() -> None:
    """With every AP on 6, channels 1 and 11 have no measurement and the text must say so."""
    recs = optimize_24ghz(_locked_to_six([90, 85, 80]), neighbour_data={1: 1.0, 6: 1.0, 11: 1.0})

    first = recs[0]['rationale']
    by_channel = {c['channel']: c for c in first['candidates']}
    assert by_channel[6]['measured'] is True and by_channel[6]['measured_util'] == 85.0
    assert by_channel[1]['measured'] is False and by_channel[1]['measured_util'] is None
    assert by_channel[11]['measured'] is False
    assert 'unmeasured' in first['summary']


def test_optimize_24ghz_summary_explains_a_move_and_a_keep() -> None:
    recs = optimize_24ghz(_locked_to_six([95, 90, 85]), neighbour_data={1: 5.0, 6: 5.0, 11: 5.0})
    summaries = {r['name']: r['rationale']['summary'] for r in recs}

    moved = [r['name'] for r in recs if r['change_needed']]
    kept = [r['name'] for r in recs if not r['change_needed']]
    assert moved and kept
    for name in moved:
        assert 'emptiest channel' in summaries[name] and 'vs ' in summaries[name]
    for name in kept:
        assert summaries[name].startswith('stay on ch 6')


def test_optimize_24ghz_tie_summary_names_both_scores_and_the_rule() -> None:
    aps = [
        _ap('a', ch_24=1, util_24=40, sta_24=5),
        _ap('b', ch_24=6, util_24=38, sta_24=5),
        _ap('c', ch_24=11, util_24=36, sta_24=5),
    ]
    recs = optimize_24ghz(aps)
    within = [r for r in recs if r['rationale']['within_tolerance']]
    assert within
    for r in within:
        summary = r['rationale']['summary']
        assert 'a tie on this data' in summary
        assert 'current channel kept' in summary
        assert f'{SCORE_TIE_24GHZ:g} points' in summary


def test_scoring_basis_24ghz_reports_measured_and_unmeasured_channels() -> None:
    aps = [
        {'current_channel': 6, 'utilization': 90},
        {'current_channel': 6, 'utilization': 80},
        {'current_channel': 3, 'utilization': 10},  # non-standard -> nearest (1)
    ]
    basis = scoring_basis_24ghz(aps, [1, 6, 11], {1: 3.0, 6: 50.0, 11: 0.0})

    assert basis[6] == {
        'measured': True,
        'measured_util': 85.0,
        'occupants_now': 2,
        'neighbour_score': 50.0,
        'neighbour_penalty': 35.0,  # capped
    }
    assert basis[1]['measured'] is True and basis[1]['occupants_now'] == 1
    assert basis[11] == {
        'measured': False,
        'measured_util': None,
        'occupants_now': 0,
        'neighbour_score': 0.0,
        'neighbour_penalty': 0.0,
    }


def test_optimize_5ghz_has_a_rationale_too() -> None:
    aps = [_ap('a', ch_5=100, util_5=70, sta_5=1), _ap('b', ch_5=36, util_5=2, sta_5=1)]
    recs = optimize_5ghz(aps)

    for r in recs:
        rationale = r['rationale']
        assert rationale['summary']
        assert len(rationale['candidates']) == 6
        [chosen] = [c for c in rationale['candidates'] if c['chosen']]
        assert block_80mhz(r['recommended_channel']) == chosen['primary']
        assert 'next best' in rationale['summary']


def _state(aps: list[dict], neighbours: dict | None = None) -> dict:
    return {
        'timestamp': '2026-10-29T13:21:25',
        'aps': aps,
        'neighbour_scores': {'5ghz': {}, '24ghz': neighbours or {}},
    }


def test_report_formats_carry_the_rationale_and_scoring_basis() -> None:
    aps = _locked_to_six([95, 90, 85])
    neighbours = {1: 12.0, 6: 30.0, 11: 18.0}
    rec_24 = optimize_24ghz(aps, neighbours)
    report = generate_report(_state(aps, neighbours), [], rec_24)

    assert set(report['scoring_basis_24ghz']) == {1, 6, 11}
    assert report['scoring_rules_24ghz']

    markdown = format_report_markdown(report)
    assert '| Why |' in markdown
    assert '## 2.4GHz Scoring Basis' in markdown
    assert 'unmeasured (no AP there)' in markdown
    for r in rec_24:
        assert r['rationale']['summary'] in markdown

    table = format_report_table(report)
    assert table.count('why:') == len(rec_24)


def test_report_formats_tolerate_recommendations_without_a_rationale() -> None:
    """Older snapshots/tests build recommendations by hand; the formatters must not care."""
    legacy = [
        {
            'device_id': 'x',
            'name': 'legacy',
            'current_channel': 1,
            'recommended_channel': 6,
            'current_utilization': 50,
            'change_needed': True,
        }
    ]
    report = generate_report(_state([]), [], legacy)
    assert '| legacy |' in format_report_markdown(report)
    assert 'why:' not in format_report_table(report)


# ─── Defect 5: the IoT channel lock ──────────────────────────────────────────


IOT_WLAN = {
    '_id': '0560b644',
    'name': 'IoT',
    'enabled': True,
    'wlan_bands': ['2g'],
    'iot_channel_lock': True,
    'iot_dtim_lock': True,
    'enhanced_iot': True,
}


def test_iot_channel_locked_wlans_flags_an_enabled_2g_lock_only() -> None:
    wlans = [
        IOT_WLAN,
        {**IOT_WLAN, '_id': 'off', 'name': 'Disabled', 'enabled': False},
        {**IOT_WLAN, '_id': '5g', 'name': 'FiveOnly', 'wlan_bands': ['5g']},
        {**IOT_WLAN, '_id': 'nolock', 'name': 'Main', 'iot_channel_lock': False},
        {
            '_id': 'legacy',
            'name': 'Legacy',
            'enabled': True,
            'wlan_band': '2g',
            'iot_channel_lock': True,
        },
        {'_id': 'bandless', 'name': 'Bandless', 'iot_channel_lock': True},
        'not-a-dict',
    ]

    locked = iot_channel_locked_wlans(wlans)  # type: ignore[arg-type]

    assert [w['name'] for w in locked] == ['IoT', 'Legacy', 'Bandless']
    assert locked[0] == {'name': 'IoT', 'wlan_id': '0560b644', 'bands': ['2g']}


def test_iot_channel_locked_wlans_is_empty_without_locks() -> None:
    assert iot_channel_locked_wlans([]) == []
    assert iot_channel_locked_wlans([{**IOT_WLAN, 'iot_channel_lock': False}]) == []


def test_describe_iot_channel_lock_names_the_ssid_the_field_and_the_fix() -> None:
    text = describe_iot_channel_lock([{'name': 'IoT', 'wlan_id': 'x', 'bands': ['2g']}])
    assert "'IoT'" in text
    assert 'iot_channel_lock' in text
    assert 'api.err.RadioChannelLockedByIot' in text
    assert 'Untick' in text


def test_generate_report_warns_when_a_lock_blocks_24ghz_changes() -> None:
    aps = _locked_to_six([95, 90, 85])
    rec_24 = optimize_24ghz(aps, {1: 5.0, 6: 5.0, 11: 5.0})
    locks = iot_channel_locked_wlans([IOT_WLAN])

    report = generate_report(_state(aps), [], rec_24, iot_channel_locks=locks)

    assert report['iot_channel_locks'] == locks
    [warning] = report['warnings']
    assert "'IoT'" in warning
    assert warning in format_report_markdown(report)
    assert warning in format_report_table(report)


def test_generate_report_has_no_warning_without_changes_or_locks() -> None:
    aps = _locked_to_six([95, 90, 85])
    rec_24 = optimize_24ghz(aps, {1: 5.0, 6: 5.0, 11: 5.0})
    assert 'warnings' not in generate_report(_state(aps), [], rec_24, iot_channel_locks=[])
    assert 'iot_channel_locks' not in generate_report(_state(aps), [], rec_24)


def test_describe_apply_error_translates_the_iot_lock_refusal() -> None:
    raw = RuntimeError(
        '[API_ERROR] HTTP 400: {"meta":{"rc":"error","radio":"ng",'
        '"msg":"api.err.RadioChannelLockedByIot"},"data":[]}'
    )
    text = describe_apply_error(raw)
    assert text.startswith('FAILED: channel locked by an SSID')
    assert 'api.err.RadioChannelLockedByIot' in text
    assert describe_apply_error(RuntimeError('boom')) == 'FAILED: boom'


# ─── Clearing the lock from the CLI (`--unlock-iot`) ─────────────────────────


async def test_unlock_iot_channel_patches_only_the_lock_field_per_ssid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict, bool]] = []

    async def _fake_update(ssid: str, patch: dict, dry_run: bool = True, **_: object) -> dict:
        calls.append((ssid, patch, dry_run))
        diff = {k: (True, v) for k, v in patch.items()}
        return {'ssid': ssid, 'diff': diff, 'applied': not dry_run}

    monkeypatch.setattr(channel_optimiser, 'update_wlan_settings', _fake_update)
    locked = [
        {'name': 'IoT', 'wlan_id': 'a', 'bands': ['2g']},
        {'name': 'Legacy', 'wlan_id': 'b', 'bands': []},
    ]

    results = await channel_optimiser.unlock_iot_channel(locked, dry_run=False)

    assert calls == [
        ('IoT', {'iot_channel_lock': False}, False),
        ('Legacy', {'iot_channel_lock': False}, False),
    ]
    assert [r['ssid'] for r in results] == ['IoT', 'Legacy']
    assert all(r['applied'] for r in results)


async def test_unlock_iot_channel_dry_run_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def _fake_update(ssid: str, patch: dict, dry_run: bool = True, **_: object) -> dict:
        seen.append(dry_run)
        return {'ssid': ssid, 'diff': {}, 'applied': False}

    monkeypatch.setattr(channel_optimiser, 'update_wlan_settings', _fake_update)
    await channel_optimiser.unlock_iot_channel([{'name': 'IoT', 'wlan_id': 'a', 'bands': ['2g']}])
    assert seen == [True]


async def test_apply_auto_channel_unlocks_before_writing_radios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def _fake_update(ssid: str, patch: dict, dry_run: bool = True, **_: object) -> dict:
        order.append(f'unlock:{ssid}')
        return {'ssid': ssid, 'diff': {'iot_channel_lock': (True, False)}, 'applied': True}

    async def _fake_apply(changes: list[dict], dry_run: bool = True) -> list[dict]:
        order.append(f'apply:{len(changes)}:{dry_run}')
        return [
            {
                'device_id': c['device_id'],
                'name': c['device_id'],
                'radio': c['radio'],
                'status': 'APPLIED',
            }
            for c in changes
        ]

    monkeypatch.setattr(channel_optimiser, 'update_wlan_settings', _fake_update)
    monkeypatch.setattr(channel_optimiser, 'apply_radio_config', _fake_apply)
    changes = [
        {'device_id': 'x', 'radio': 'ng', 'channel': 1},
        {'device_id': 'y', 'radio': 'ng', 'channel': 11},
    ]

    outcome = await channel_optimiser.apply_auto_channel(
        changes, unlock=[{'name': 'IoT', 'wlan_id': 'a', 'bands': ['2g']}]
    )

    assert order == ['unlock:IoT', 'apply:2:False']
    assert [u['ssid'] for u in outcome['unlocked']] == ['IoT']
    assert [r['status'] for r in outcome['results']] == ['APPLIED', 'APPLIED']


async def test_apply_auto_channel_without_unlock_touches_no_wlan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _never(*_: object, **__: object) -> dict:
        raise AssertionError('no WLAN write expected')

    async def _fake_apply(changes: list[dict], dry_run: bool = True) -> list[dict]:
        return []

    monkeypatch.setattr(channel_optimiser, 'update_wlan_settings', _never)
    monkeypatch.setattr(channel_optimiser, 'apply_radio_config', _fake_apply)

    empty = {'unlocked': [], 'results': []}
    assert await channel_optimiser.apply_auto_channel([], unlock=None) == empty
    assert await channel_optimiser.apply_auto_channel([], unlock=[]) == empty


async def test_apply_auto_channel_stops_before_radios_when_the_unlock_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guard-field drift or a reverted write must not be followed by seven radio PUTs."""
    from unifi_mapper.core.utils.errors import ErrorCodes, ToolError

    async def _drifted(ssid: str, patch: dict, dry_run: bool = True, **_: object) -> dict:
        raise ToolError(message='WLAN write did not verify', error_code=ErrorCodes.API_ERROR)

    async def _never(*_: object, **__: object) -> list[dict]:
        raise AssertionError('radios must not be written after a failed unlock')

    monkeypatch.setattr(channel_optimiser, 'update_wlan_settings', _drifted)
    monkeypatch.setattr(channel_optimiser, 'apply_radio_config', _never)

    with pytest.raises(ToolError, match='did not verify'):
        await channel_optimiser.apply_auto_channel(
            [{'device_id': 'x', 'radio': 'ng', 'channel': 1}],
            unlock=[{'name': 'IoT', 'wlan_id': 'a', 'bands': ['2g']}],
        )


# ─── Defect 6: band argument casing ──────────────────────────────────────────


@pytest.mark.parametrize(
    ('given', 'expected'),
    [('2.4GHz', '2.4ghz'), ('5GHz', '5ghz'), (' Both ', 'both'), ('2.4ghz', '2.4ghz')],
)
def test_normalise_band_accepts_any_casing(given: str, expected: str) -> None:
    assert normalise_band(given) == expected


def test_normalise_band_rejects_unknown_values_loudly() -> None:
    with pytest.raises(ValueError, match='band must be one of'):
        normalise_band('6ghz')
