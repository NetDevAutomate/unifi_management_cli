"""Compare two actual APs through the same public read-only capture."""

import asyncio
import json
import pytest
from collections import Counter
from tests.diagnostics.ap_room.collection_helpers import (
    AP,
    CLIENT,
    EPOCH,
    SWITCH,
    ManualClock,
    ScriptedReader,
    inventory,
)


OFFICE = '02:00:00:00:01:02'


def pair_inventory(**changes):
    return [
        *inventory(name='Lounge', ip='192.0.2.10', **changes),
        *inventory(
            name='Office',
            mac=OFFICE,
            ip='192.0.2.11',
            model='U7-Pro-XG-Wall',
            **changes,
        ),
    ]


async def test_actual_aps_share_one_inventory_and_each_static_query():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': pair_inventory()}]})

    report = await RoomComparator(reader=reader, clock=clock).compare('Lounge', '192.0.2.11')

    assert report.left.target.name == 'Lounge'
    assert report.left.target.mac == AP
    assert report.right.target.name == 'Office'
    assert report.right.target.mac == OFFICE
    assert report.right.target.model == 'U7-Pro-XG-Wall'
    assert report.capture.accepted_device_snapshots == 1
    queries = Counter((query.source_id, query.path) for query, _, _ in reader.calls)
    assert queries['baseline_devices', 'stat/device'] == 1
    for source_id, path in (
        ('clients', 'stat/sta'),
        ('wlans', 'rest/wlanconf'),
        ('profiles', 'rest/portconf'),
        ('networks', 'rest/networkconf'),
        ('health', 'stat/health'),
        ('sysinfo', 'stat/sysinfo'),
        ('ap_groups', 'apgroups'),
    ):
        assert queries[source_id, path] == 1
    assert not any(query.path.startswith(('cmd/', 'set/')) for query, _, _ in reader.calls)


@pytest.mark.parametrize(
    ('reference', 'rows', 'error_code'),
    [
        (AP, pair_inventory(), 'INVALID_PARAMETERS'),
        ('missing', pair_inventory(), 'DEVICE_NOT_FOUND'),
        (
            'Office',
            [*pair_inventory(), *inventory(name='Office', mac='02:00:00:00:01:03')],
            'INVALID_PARAMETERS',
        ),
        (
            'Switch',
            [*pair_inventory(), *inventory(name='Switch', type='usw', mac='02:00:00:00:02:01')],
            'DEVICE_NOT_FOUND',
        ),
    ],
)
async def test_invalid_second_selector_fails_before_optional_reads_or_sample_wait(
    reference, rows, error_code
):
    from unifi_mapper.core.utils.errors import ToolError
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': rows}]})

    with pytest.raises(ToolError) as caught:
        await RoomComparator(reader=reader, clock=clock).compare(
            'Lounge', reference, sample_seconds=100
        )

    assert caught.value.error_code == error_code
    assert clock.sleeps == []
    assert [query.source_id for query, _, _ in reader.calls] == ['baseline_devices']


def sampled_pair(elapsed=0, *, right_retries=20, right_time=None):
    rows = pair_inventory(last_seen=EPOCH + elapsed, uptime=1000 + elapsed)
    for index, row in enumerate(rows):
        row['vap_table'] = [
            {
                'radio': 'na',
                'band': '5GHz',
                'bssid': f'02:00:00:00:10:0{index + 1}',
                'wlanconf_id': 'house',
                'channel': 36 if index == 0 else 44,
                'channel_width_mhz': 80,
                'tx_packets': 1000 + (100 if elapsed else 0),
                'tx_retries': 100 + ((10 if index == 0 else right_retries) if elapsed else 0),
            }
        ]
        row['radio_table_stats'] = [
            {
                'radio': 'na',
                'channel': row['vap_table'][0]['channel'],
                'cu_total': 12 + index,
                'num_sta': index + 1,
            }
        ]
    if right_time is not None:
        rows[1]['last_seen'] = EPOCH + right_time
    return rows


async def test_sample_uses_one_wait_one_followup_and_owner_timed_retry_comparison():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    class YieldingClock(ManualClock):
        async def sleep_until(self, when):
            await asyncio.sleep(0)
            await super().sleep_until(when)

    clock = YieldingClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': sampled_pair()},
                {'data': sampled_pair(100)},
            ]
        },
    )

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    assert clock.sleeps == [100]
    assert sum(query.path == 'stat/device' for query, _, _ in reader.calls) == 2
    assert report.capture.accepted_device_snapshots == 2
    assert report.capture.baseline_received_at.timestamp() == EPOCH
    assert report.capture.followup_received_at.timestamp() == EPOCH + 100
    assert report.left.captured_at == report.right.captured_at
    assert report.left.bands == report.right.bands == ('5GHz',)
    retry = next(row for row in report.metrics if row.name == 'retry_attempt_ratio_percent')
    assert retry.scope == 'vap'
    assert retry.band == '5GHz'
    assert retry.left.value == 10
    assert retry.right.value == 20
    assert retry.left.subject.owner_mac == AP
    assert retry.right.subject.owner_mac == OFFICE
    assert retry.left.elapsed_seconds == retry.right.elapsed_seconds == 100
    assert retry.left_window == retry.right_window
    assert retry.left_window.started_at.timestamp() == EPOCH
    assert retry.left_window.ended_at.timestamp() == EPOCH + 100
    assert retry.delta_right_minus_left == 10
    assert retry.delta_unit == 'percentage points'
    assert any('different clients' in note for note in report.limitations)


async def test_observed_clients_and_port_configuration_do_not_need_a_model_catalogue_entry():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    rows = pair_inventory()
    rows[0]['uplink'] = {'uplink_mac': SWITCH, 'uplink_remote_port': 5}
    rows[1]['uplink'] = {'uplink_mac': SWITCH, 'uplink_remote_port': 6}
    rows[1]['radio_table_stats'] = [{'radio': '6e', 'channel': 37, 'num_sta': 1}]
    rows.append(
        {
            'mac': SWITCH,
            'type': 'usw',
            'state': 1,
            'last_seen': EPOCH,
            'port_table': [
                {'port_idx': 5, 'speed': 1000, 'connected_device_mac': AP},
                {'port_idx': 6, 'speed': 2500, 'connected_device_mac': OFFICE},
            ],
            'port_overrides': [{'port_idx': 5, 'autoneg': False, 'speed': 1000}],
        }
    )
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': rows}],
            'stat/sta': [
                {
                    'data': [
                        {
                            'mac': CLIENT,
                            'ap_mac': OFFICE,
                            'is_wired': False,
                            'last_seen': EPOCH,
                            'radio': '6e',
                        }
                    ]
                }
            ],
        },
    )

    report = await RoomComparator(reader=reader, clock=clock).compare('Lounge', 'Office')

    assert report.left.current_clients == 0
    assert report.right.current_clients == 1
    assert report.right.bands == ('6GHz',)
    assert report.left.attachment['negotiated_mbps'] == 1000
    assert report.left.attachment['configured_cap_mbps'] == 1000
    assert report.right.attachment['negotiated_mbps'] == 2500
    assert report.right.attachment['configured_cap_mbps'] is None
    assert report.right.attachment['local_port_max_mbps'] is None
    assert report.left.attachment['evidence_refs']
    assert report.right.client_evidence_refs
    assert all('catalogue' not in source.id for source in report.sources)
    available = {ref.id for ref in report.evidence}
    assert set(report.left.attachment['evidence_refs']) <= available
    assert set(report.right.client_evidence_refs) <= available


@pytest.mark.parametrize('failure', ['missing_counter', 'invalid_counter', 'stale', 'disappeared'])
async def test_unreliable_right_metrics_preserve_valid_left_measurements_without_delta(failure):
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    after = sampled_pair(100)
    if failure == 'missing_counter':
        after[1]['vap_table'][0].pop('tx_retries')
    elif failure == 'invalid_counter':
        after[1]['vap_table'][0]['tx_retries'] = True
    elif failure == 'stale':
        after[1]['last_seen'] = EPOCH - 500
    else:
        after = after[:1]
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': sampled_pair()},
                {'data': after},
            ]
        },
    )

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    retry = next(row for row in report.metrics if row.name == 'retry_attempt_ratio_percent')
    assert retry.left.validity == 'Valid'
    assert retry.left.value == 10
    assert retry.right.validity == 'Unknown'
    assert retry.right.value is None
    assert retry.delta_right_minus_left is None
    assert report.right.sampling_status in ('Partial', 'Unknown')
    assert retry.right.reason in {
        'required_counter_missing',
        'invalid_counter',
        'owner_observation_stale',
        'owner_observation_missing',
    }


async def test_same_poll_with_different_owner_windows_does_not_produce_delta():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': sampled_pair()},
                {'data': sampled_pair(100, right_time=95)},
            ]
        },
    )

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    retry = next(row for row in report.metrics if row.name == 'retry_attempt_ratio_percent')
    assert retry.left.validity == retry.right.validity == 'Valid'
    assert retry.left.elapsed_seconds == 100
    assert retry.right.elapsed_seconds == 95
    assert retry.left_window != retry.right_window
    assert retry.delta_right_minus_left is None
    assert retry.reason == 'owner_windows_differ'


async def test_partial_aggregate_does_not_compare_a_subset_with_a_complete_ap():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    before, after = sampled_pair(), sampled_pair(100)
    for rows in (before, after):
        extra = dict(rows[1]['vap_table'][0], bssid='02:00:00:00:11:02', wlanconf_id='guest')
        rows[1]['vap_table'].append(extra)
    after[1]['vap_table'][1].pop('tx_retries')
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': before}, {'data': after}]})

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    aggregate = next(
        row for row in report.metrics if row.name == 'aggregate_retry_attempt_ratio_percent'
    )
    assert aggregate.left.validity == aggregate.right.validity == 'Valid'
    assert aggregate.delta_right_minus_left is None
    assert aggregate.reason == 'partial_aggregate_coverage'


async def test_cancellation_during_shared_wait_cleans_up_the_only_wait():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    class WaitingClock(ManualClock):
        def __init__(self):
            super().__init__()
            self.waiting = asyncio.Event()
            self.wait_cancelled = asyncio.Event()

        async def sleep_until(self, when):
            self.sleeps.append(when)
            self.waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.wait_cancelled.set()

    clock = WaitingClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': sampled_pair()}]})
    pending = asyncio.create_task(
        RoomComparator(reader=reader, clock=clock).compare('Lounge', 'Office', sample_seconds=100)
    )
    await asyncio.wait_for(clock.waiting.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert clock.sleeps == [100]
    assert clock.wait_cancelled.is_set()
    assert sum(query.path == 'stat/device' for query, _, _ in reader.calls) == 1


@pytest.mark.parametrize('finish', ['cancel', 'deadline'])
async def test_shared_read_is_released_on_cancellation_or_partial_deadline(finish):
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    entered, stopped = asyncio.Event(), asyncio.Event()

    async def blocked_read(query):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': pair_inventory()}],
            'stat/sta': [blocked_read],
        },
    )
    policy = AuditPolicy(snapshot_budget_seconds=0.1, finalization_seconds=0)
    pending = asyncio.create_task(
        RoomComparator(reader=reader, clock=clock, policy=policy).compare('Lounge', 'Office')
    )
    await asyncio.wait_for(entered.wait(), 1)
    if finish == 'cancel':
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        report = await asyncio.wait_for(pending, 1)
        assert report.execution == 'deadline'
        assert report.left.current_clients is None
        assert report.right.current_clients is None
        assert report.left.target.mac == AP
        assert report.right.target.mac == OFFICE
    assert stopped.is_set()
    assert sum(query.source_id == 'clients' for query, _, _ in reader.calls) == 1
    count = len(reader.calls)
    await asyncio.sleep(0)
    assert len(reader.calls) == count


async def test_comparison_cache_does_not_leak_between_calls():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': pair_inventory()}, {'data': pair_inventory()}],
        },
    )
    comparator = RoomComparator(reader=reader, clock=clock)

    first = await comparator.compare('Lounge', 'Office')
    second = await comparator.compare('Lounge', 'Office')

    assert first.left.target == second.left.target
    assert sum(query.source_id == 'baseline_devices' for query, _, _ in reader.calls) == 2


async def test_compact_report_bounds_many_vaps_and_keeps_resolvable_proofs():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    before, after = sampled_pair(), sampled_pair(100)
    for rows in (before, after):
        for owner_index, owner in enumerate(rows):
            original = owner['vap_table'][0]
            owner['vap_table'] = [
                dict(
                    original,
                    bssid=f'02:00:01:{owner_index:02x}:{index:02x}:01',
                    wlanconf_id=f'wlan-{index}',
                )
                for index in range(90)
            ]
            owner['irrelevant_controller_detail'] = 'large raw device payload ' * 10000
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': before}, {'data': after}]})

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    encoded = json.dumps(report.to_json_dict(), separators=(',', ':'), ensure_ascii=False)
    assert len(encoded.encode()) <= 64 * 1024
    assert 'large raw device payload' not in encoded
    assert report.truncation.rows_omitted > 0
    assert report.truncation.encoded_bytes == len(encoded.encode())
    available = {ref.id for ref in report.evidence}
    assert all(
        set(metric.evidence_refs) <= available
        for row in report.metrics
        for metric in (row.left, row.right)
        if metric
    )
    edited = report.to_json_dict()
    edited['left']['target']['name'] = 'changed'
    assert report.left.target.name == 'Lounge'


async def test_renderer_shows_actual_models_invalid_metrics_and_observational_limits():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator, render_comparison

    clock = ManualClock()
    before, after = sampled_pair(), sampled_pair(100)
    after[1]['vap_table'][0].pop('tx_retries')
    reader = ScriptedReader(clock, {'stat/device': [{'data': before}, {'data': after}]})
    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    for markdown in (False, True):
        rendered = render_comparison(report, markdown=markdown)
        assert 'Lounge' in rendered
        assert 'Office' in rendered
        assert 'U7-Pro-XG-Wall' in rendered
        assert '5GHz' in rendered
        assert 'Unknown' in rendered
        assert 'required_counter_missing' in rendered.replace('\\_', '_')
        assert 'different clients' in rendered
        assert 'controlled benchmark' in rendered


@pytest.mark.parametrize('missing_source', ['timeout', 'query_limit'])
async def test_unread_client_source_preserves_unknown_count_without_fabricated_proof(
    missing_source,
):
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': pair_inventory()}],
            'stat/sta': [TimeoutError('deadline')],
        },
    )
    policy = AuditPolicy(max_queries=1) if missing_source == 'query_limit' else AuditPolicy()

    report = await RoomComparator(reader=reader, clock=clock, policy=policy).compare(
        'Lounge', 'Office'
    )

    assert report.left.current_clients is None
    assert report.right.current_clients is None
    assert report.left.clients_status == report.right.clients_status == 'Unknown'
    assert report.left.client_evidence_refs == report.right.client_evidence_refs == ()
    assert not any(reference.source_id == 'clients' for reference in report.evidence)
    source = next(source for source in report.sources if source.id == 'clients')
    expected_reason = 'deadline' if missing_source == 'timeout' else 'query_limit'
    assert source.left.stop_reason == source.right.stop_reason == expected_reason


@pytest.mark.parametrize(('baseline_delay', 'expected_snapshots'), [(51, 2), (60, 1)])
async def test_slow_accepted_baseline_keeps_original_deadline_and_available_observations(
    baseline_delay, expected_snapshots
):
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {
                    '_delay': baseline_delay,
                    'data': pair_inventory(last_seen=EPOCH + baseline_delay),
                },
                {'data': pair_inventory(last_seen=EPOCH + baseline_delay + 100)},
            ],
        },
    )

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    assert report.left.target.mac == AP
    assert report.right.target.mac == OFFICE
    assert report.capture.accepted_device_snapshots == expected_snapshots
    assert all(deadline == 165 for _, _, deadline in reader.calls)
    assert clock.now <= 165
    if expected_snapshots == 1:
        assert report.left.sampling_status == report.right.sampling_status == 'Unknown'
        assert 'insufficient_budget' in report.left.sampling_reasons
        assert 'insufficient_budget' in report.right.sampling_reasons
        assert clock.sleeps == []
    else:
        assert clock.sleeps == [baseline_delay + 100]


async def test_upstream_omissions_are_preserved_per_ap_without_comparison_clipping():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': pair_inventory()}],
            'stat/sta': [
                {
                    'data': [
                        {
                            'mac': CLIENT,
                            'ap_mac': AP,
                            'is_wired': False,
                            'last_seen': EPOCH,
                            'radio': 'na',
                        }
                    ]
                }
            ],
            'stat/event': [
                {
                    'data': [
                        {
                            '_id': 'recent-lounge-visitor',
                            'time': EPOCH - 10,
                            'key': 'EVT_WU_Connected',
                            'ap': AP,
                            'user': '02:00:00:00:03:02',
                        }
                    ],
                }
            ],
        },
    )

    report = await RoomComparator(
        reader=reader, clock=clock, policy=AuditPolicy(max_clients=1)
    ).compare('Lounge', 'Office')

    assert report.left.upstream_truncation.rows_omitted == 1
    assert report.right.upstream_truncation.rows_omitted == 0
    assert report.truncation.rows_omitted == 0
    assert report.left.current_clients == 1


async def test_switch_owned_rates_keep_separate_port_owners_and_their_observation_windows():
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparator

    other_switch = '02:00:00:00:02:02'
    before, after = sampled_pair(), sampled_pair(100)
    for snapshot, elapsed in ((before, 0), (after, 100)):
        for index, (switch_mac, port_index, ap_mac) in enumerate(
            ((SWITCH, 5, AP), (other_switch, 7, OFFICE))
        ):
            snapshot[index]['uplink'] = {
                'uplink_mac': switch_mac,
                'uplink_remote_port': port_index,
            }
            own_elapsed = elapsed - 5 if index == 1 and elapsed else elapsed
            snapshot.append(
                {
                    'mac': switch_mac,
                    'type': 'usw',
                    'state': 1,
                    'last_seen': EPOCH + own_elapsed,
                    'uptime': 1000 + own_elapsed,
                    'port_table': [
                        {
                            'port_idx': port_index,
                            'connected_device_mac': ap_mac,
                            'rx_bytes': 2000 if elapsed else 1000,
                            'tx_bytes': 4000 if elapsed else 2000,
                            'rx_errors': 0,
                        }
                    ],
                }
            )
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': before}, {'data': after}]})

    report = await RoomComparator(reader=reader, clock=clock).compare(
        'Lounge', 'Office', sample_seconds=100
    )

    rx = next(
        row
        for row in report.metrics
        if row.scope == 'switch_port' and row.name == 'rx_bits_per_second'
    )
    assert rx.left.subject.owner_mac == SWITCH
    assert rx.right.subject.owner_mac == other_switch
    assert rx.left.subject.port_index == 5
    assert rx.right.subject.port_index == 7
    assert rx.left.value == 80
    assert rx.right.value == pytest.approx(8000 / 95)
    assert rx.left.elapsed_seconds == 100
    assert rx.right.elapsed_seconds == 95
    assert rx.left_window != rx.right_window
    assert rx.delta_right_minus_left is None
    assert rx.reason == 'owner_windows_differ'
    assert f'baseline:{SWITCH}' in rx.left.evidence_refs
    assert f'followup:{other_switch}' in rx.right.evidence_refs
