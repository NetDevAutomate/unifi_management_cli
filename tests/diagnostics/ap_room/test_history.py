"""Bounded modern/legacy history with exact association and change provenance."""

from collection_helpers import AP, CLIENT, EPOCH, ManualClock, ScriptedReader, inventory, source
from unifi_mapper.diagnostics.ap_room.collector import AuditCollector
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, AuditRequest


def event(identifier, *, ap=AP, time=EPOCH - 10, **fields):
    return {
        '_id': identifier,
        'time': time,
        'key': 'EVT_WU_Connected',
        'ap': ap,
        'user': CLIENT,
        **fields,
    }


async def test_page_limit_is_partial_even_when_matching_rows_are_not_clipped():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/client-alert': [{'data': [event(str(i)) for i in range(100)]}],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(max_history_pages=1)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    result = source(evidence, 'client_alert')
    assert result.status == 'Partial'
    assert result.stop_reason == 'page_limit'
    assert result.retention == 'Unknown'
    assert result.matching == result.retained == 100
    assert evidence.associations[0].client_mac == CLIENT
    assert evidence.records['history'][0]['evidence_id'].startswith('client_alert:')


async def test_history_window_ends_after_followup_and_retains_interval_changes():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}, {'_delay': 2, 'data': inventory()}],
            'system-log/admin-activity': [
                {
                    'data': [
                        {
                            '_id': 'changed',
                            'timestamp': (EPOCH + 15) * 1000,
                            'key': 'DEVICE_CONFIG_CHANGED',
                            'device_mac': AP,
                            'radio': 'na',
                        }
                    ]
                }
            ],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    assert len(evidence.changes) == 1
    assert evidence.changes[0].owner_mac == AP
    assert evidence.changes[0].radio == 'na'
    query = next(query for query, _, _ in reader.calls if query.source_id == 'admin_activity')
    assert query.parameters['timestampTo'] == (EPOCH + 32) * 1000
    assert query.parameters['timestampFrom'] == (EPOCH + 32 - 86400) * 1000
    assert source(evidence, 'admin_activity').requested_end == evidence.snapshots[-1].received_at
    history_calls = [
        started
        for query, started, _ in reader.calls
        if query.source_id in ('stat_event', 'alarms', 'admin_activity')
    ]
    assert min(history_calls) >= 32


async def test_repeated_legacy_page_is_detected_with_no_event_ids():
    clock = ManualClock()
    page = [dict(event(str(i)), _id=None) for i in range(2)]
    page[1]['time'] -= 1
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{'data': page}, {'data': page}],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(history_page_size=2)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    result = source(evidence, 'stat_event')
    assert result.stop_reason == 'repeated_page'
    assert result.status == 'Partial'
    assert (result.examined, result.unique, result.matching, result.retained) == (4, 2, 2, 2)
    assert len(evidence.associations) == 2


async def test_later_page_error_keeps_useful_rows_and_exact_source_error():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/client-alert': [
                {'data': [event('one'), event('two')]},
                {'_status': 'Unknown', '_http': 403, '_error': 'access denied'},
            ],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(history_page_size=2)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    result = source(evidence, 'client_alert')
    assert result.status == 'Partial'
    assert result.http_status == 403
    assert result.stop_reason == 'source_failure'
    assert result.retained == 2
    assert result.reasons == ('access denied',)


async def test_malformed_empty_is_unknown_and_valid_empty_is_complete():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{}],
            'system-log/client-alert': [{'meta': {'rc': 'error'}, 'data': []}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert source(evidence, 'stat_event').status == 'Unknown'
    assert source(evidence, 'client_alert').status == 'Unknown'
    assert source(evidence, 'alarms').status == 'Complete'


async def test_alarm_rows_are_time_filtered_and_row_budget_is_reported():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'list/alarm': [
                {
                    'data': [
                        event('old', time=EPOCH - 90000),
                        event('valid'),
                        event('future', time=EPOCH + 5),
                        event('unexamined'),
                    ]
                }
            ],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(max_examined_events=3)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    result = source(evidence, 'alarms')
    assert result.status == 'Partial'
    assert result.stop_reason == 'row_limit'
    assert (result.records, result.examined, result.unique, result.matching) == (4, 3, 3, 1)
    assert source(evidence, 'device_alert').stop_reason == 'row_limit'
    assert len(evidence.records['history']) == 1


async def test_modern_explicit_total_ends_a_full_page():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/client-alert': [
                {'data': [event('one'), event('two')], 'totalElements': 2}
            ],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(history_page_size=2)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    assert source(evidence, 'client_alert').status == 'Complete'
    assert source(evidence, 'client_alert').stop_reason == 'exhausted'


async def test_structured_roam_preserves_each_ap_band_and_text_is_not_a_visit():
    clock = ManualClock()
    other_ap = '02:00:00:00:01:02'
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [{'data': [{'mac': CLIENT, 'ap_mac': AP}]}],
            'stat/event': [
                {
                    'data': [
                        {
                            '_id': 'roam',
                            'time': EPOCH - 2,
                            'key': 'EVT_WU_Roam',
                            'user': CLIENT,
                            'ap_from': other_ap,
                            'ap_to': AP,
                            'radio_from': 'na',
                            'radio_to': '6e',
                        },
                        {
                            '_id': 'text',
                            'time': EPOCH - 1,
                            'key': 'EVT_WU_Connected',
                            'user': CLIENT,
                            'msg': f'Client connected to {AP}',
                        },
                        event('elsewhere', ap=other_ap),
                        event('wrong-site', site='other-site'),
                    ]
                }
            ],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    roam = [item for item in evidence.associations if item.event_kind == 'EVT_WU_Roam']
    assert [(item.role, item.ap_mac, item.band) for item in roam] == [
        ('from', other_ap, 'na'),
        ('to', AP, '6e'),
    ]
    assert sum(item.ap_mac == AP for item in evidence.associations) == 1
    assert len(evidence.associations) == 3
    assert source(evidence, 'stat_event').matching == 3


async def test_event_retention_limit_preserves_compact_change_proof_and_removed_secret_path():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/admin-activity': [
                {
                    'data': [
                        event('retained'),
                        {
                            '_id': 'clipped-change',
                            'time': EPOCH - 2,
                            'key': 'DEVICE_CONFIG_CHANGED',
                            'device_mac': AP,
                            'radio': 'na',
                            'x_authkey': 'never-publish',
                        },
                    ]
                }
            ],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(max_retained_events=1)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    assert len(evidence.records['history']) == 1
    assert evidence.changes[0].evidence_refs == ('admin_activity:clipped-change',)
    ref = next(ref for ref in evidence.evidence if ref.id == 'admin_activity:clipped-change')
    assert ref.retention == 'clipped'
    assert any(path.endswith('x_authkey') for path in evidence.sanitised_paths)
    assert source(evidence, 'admin_activity').matching == 2
    assert source(evidence, 'admin_activity').retained == 1
    assert source(evidence, 'admin_activity').status == 'Partial'


async def test_history_timeout_after_a_page_keeps_frozen_accepted_prefix():
    import pytest

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{'data': [event('one'), event('two')]}, TimeoutError('deadline')],
        },
    )
    collector = AuditCollector(reader, clock, AuditPolicy(history_page_size=2))
    with pytest.raises(TimeoutError):
        await collector.collect(AuditRequest(ap='AP A'), 85)
    assert collector.accepted is not None
    assert len(collector.accepted.associations) == 2
    assert source(collector.accepted, 'stat_event').status == 'Partial'
    assert source(collector.accepted, 'stat_event').stop_reason == 'deadline'
    assert reader.calls[-1][0].source_id == 'stat_event'


def test_generic_roam_band_does_not_claim_both_ap_bands():
    from unifi_mapper.diagnostics.ap_room.history import decode_event

    associations, _ = decode_event(
        {
            'time': EPOCH,
            'key': 'EVT_WU_Roam',
            'user': CLIENT,
            'ap_from': AP,
            'ap_to': '02:00:00:00:01:02',
            'radio': '6e',
        },
        'default',
        'stat_event',
        'stat_event:roam',
    )
    assert all(item.band is None for item in associations)


async def test_no_id_repeat_fingerprint_ignores_unrelated_volatile_metadata():
    clock = ManualClock()
    row = event('id')
    del row['_id']
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [
                {'data': [{**row, 'response_sequence': 1}]},
                {'data': [{**row, 'response_sequence': 2}]},
            ],
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(history_page_size=1)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    assert source(evidence, 'stat_event').stop_reason == 'repeated_page'
    assert source(evidence, 'stat_event').unique == 1


async def test_full_history_page_is_partial_while_the_next_page_is_pending():
    import asyncio
    import pytest
    from unifi_mapper.diagnostics.ap_room.history import HISTORY_SOURCES

    clock = ManualClock()
    entered = asyncio.Event()

    async def blocked(query):
        entered.set()
        await asyncio.Event().wait()

    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{'data': [event('one'), event('two')]}, blocked],
        },
    )
    collector = AuditCollector(reader, clock, AuditPolicy(history_page_size=2))
    task = asyncio.create_task(collector.collect(AuditRequest(ap='AP A'), 85))
    await asyncio.wait_for(entered.wait(), timeout=1)
    accepted = collector.accepted
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert accepted is not None
    assert source(accepted, 'stat_event').status == 'Partial'
    assert source(accepted, 'stat_event').stop_reason == 'in_progress'
    assert {item.id for item in accepted.sources if item.kind == 'history'} == {
        source_id for source_id, *_ in HISTORY_SOURCES
    }
    assert len(accepted.associations) == 2


async def test_actual_internal_deadline_reports_unfinished_and_unattempted_history_sources():
    import asyncio
    from unifi_mapper.diagnostics.ap_room.history import HISTORY_SOURCES
    from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor

    clock = ManualClock()
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(query):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{'data': [event('one'), event('two')]}, blocked],
        },
    )
    policy = AuditPolicy(history_page_size=2, snapshot_budget_seconds=0.1, finalization_seconds=0)
    report = await APRoomAuditor(reader=reader, clock=clock, policy=policy).run(
        AuditRequest(ap='AP A'),
    )
    assert entered.is_set() and cancelled.is_set()
    assert report.execution == 'deadline'
    assert report.history.status == 'Partial'
    assert report.clients.count_is_lower_bound is True
    assert source(report, 'stat_event').status == 'Partial'
    assert source(report, 'stat_event').stop_reason == 'deadline'
    assert source(report, 'stat_event').pages == 1
    for source_id, *_ in HISTORY_SOURCES[1:]:
        assert source(report, source_id).status == 'Unknown'
        assert source(report, source_id).stop_reason == 'deadline'
        assert source(report, source_id).pages == 0
    assert reader.calls[-1][0].source_id == 'stat_event'


async def test_external_cancellation_during_history_propagates_from_the_public_auditor():
    import asyncio
    import pytest
    from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor

    clock = ManualClock()
    entered = asyncio.Event()

    async def blocked(query):
        entered.set()
        await asyncio.Event().wait()

    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [{'data': [event('one'), event('two')]}, blocked],
        },
    )
    task = asyncio.create_task(
        APRoomAuditor(
            reader=reader,
            clock=clock,
            policy=AuditPolicy(history_page_size=2),
        ).run(AuditRequest(ap='AP A'))
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reader.calls[-1][0].source_id == 'stat_event'


def modern_event(key, parameters, **fields):
    return {'key': key, 'timestamp': (EPOCH - 5) * 1000, 'parameters': parameters, **fields}


async def test_modern_parameter_objects_prove_target_visits_and_explicit_roam_bands():
    from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor

    other_ap = '02:00:00:00:01:02'
    rows = [
        modern_event(
            'CLIENT_CONNECTED',
            {
                'CLIENT': {'id': CLIENT, 'name': 'Example Client'},
                'DEVICE': {'id': AP, 'name': 'Example AP'},
                'RADIO_BAND': {'name': '6e'},
            },
            _id='connected',
        ),
        modern_event(
            'CLIENT_ROAMED',
            {
                'CLIENT': {'id': CLIENT},
                'DEVICE_FROM': {'id': other_ap},
                'DEVICE_TO': {'id': AP},
                'RADIO_BAND': {'name': '6e'},
                'PREVIOUS_RADIO_BAND': {'name': 'na'},
            },
            _id='roamed',
        ),
    ]
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/client-alert': [{'data': rows}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert source(evidence, 'client_alert').matching == 2
    assert [(item.role, item.ap_mac, item.band) for item in evidence.associations] == [
        ('associated', AP, '6e'),
        ('from', other_ap, 'na'),
        ('to', AP, '6e'),
    ]
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/client-alert': [{'data': rows}],
        },
    )
    report = await APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap='AP A'))
    assert report.clients.recent_visitors == (CLIENT,)
    assert report.clients.demonstrated_recent_visitor_count == 1
    requirement = next(
        item for item in report.clients.requirements if item.key.endswith('.six_ghz_demonstrated')
    )
    assert requirement.status == 'Met'


def test_modern_parameters_participate_in_fingerprints_without_ids():
    from unifi_mapper.diagnostics.ap_room.history import event_identity

    parameters = {'CLIENT': {'id': CLIENT}, 'DEVICE': {'id': AP}, 'RADIO_BAND': {'name': '6e'}}
    original = modern_event('CLIENT_CONNECTED', parameters)
    different_client = modern_event(
        'CLIENT_CONNECTED',
        {
            **parameters,
            'CLIENT': {'id': '02:00:00:00:03:02'},
        },
    )
    different_band = modern_event(
        'CLIENT_CONNECTED',
        {
            **parameters,
            'RADIO_BAND': {'name': 'na'},
        },
    )
    assert (
        len(
            {
                event_identity(item)
                for item in (
                    original,
                    different_client,
                    different_band,
                )
            }
        )
        == 3
    )


async def test_modern_channel_and_admin_changes_use_only_explicit_device_scope():
    other = '02:00:00:00:01:02'
    channel = modern_event(
        'AP_CHANGED_CHANNELS',
        {
            'DEVICE': {'id': AP},
            'CHANNEL': {'id': '6', 'name': '6', 'radio_band': 'ng'},
            'PREVIOUS_CHANNEL': {'id': '11', 'name': '11', 'radio_band': 'ng'},
        },
        _id='channel',
    )
    admin = [
        modern_event(
            'MADE_CHANGES_ONE_SETTING_OBJECT',
            {},
            _id='device-setting',
            meta={'collection': 'device', 'id': AP},
        ),
        modern_event(
            'MADE_CHANGES_MULTIPLE_SETTING_OBJECTS',
            {},
            _id='wlan-setting',
            meta={'collection': 'wlanconf', 'id': 'example-wlan-id'},
            updates=[{'reference_collection': 'device', 'old_value': [AP], 'new_value': [other]}],
        ),
        modern_event(
            'MADE_CHANGES_ONE_SETTING_OBJECT',
            {},
            _id='unscoped-wlan',
            meta={'collection': 'wlanconf', 'id': 'example-wlan-id'},
            updates=[{'reference_collection': 'wlanconf', 'old_value': AP, 'new_value': other}],
        ),
    ]
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'system-log/device-alert': [{'data': [channel]}],
            'system-log/admin-activity': [{'data': admin}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert source(evidence, 'device_alert').matching == 1
    assert source(evidence, 'admin_activity').matching == 2
    channel_change = next(item for item in evidence.changes if item.kind == 'AP_CHANGED_CHANNELS')
    assert channel_change.owner_mac == AP
    assert channel_change.radio == 'ng'
    settings = [
        item for item in evidence.changes if item.kind == 'MADE_CHANGES_MULTIPLE_SETTING_OBJECTS'
    ]
    assert {item.owner_mac for item in settings} == {AP, other}
    assert len(evidence.changes) == 4


def test_modern_display_names_and_channel_numbers_are_not_identity_or_band_evidence():
    from unifi_mapper.diagnostics.ap_room.history import decode_event

    associations, changes = decode_event(
        modern_event(
            'CLIENT_CONNECTED',
            {
                'CLIENT': {'id': 'example-client-id', 'name': CLIENT},
                'DEVICE': {'id': 'example-device-id', 'name': AP},
                'RADIO_BAND': {'name': '6e'},
            },
        ),
        'default',
        'client_alert',
        'client_alert:unscoped',
    )
    assert not associations and not changes
    _, changes = decode_event(
        modern_event(
            'AP_CHANGED_CHANNELS',
            {
                'DEVICE': {'id': AP},
                'CHANNEL': {'id': '6', 'name': '6'},
            },
        ),
        'default',
        'device_alert',
        'device_alert:unknown-band',
    )
    assert len(changes) == 1
    assert changes[0].radio is None and changes[0].band is None


def test_modern_channel_band_keeps_independent_five_ghz_metrics_usable():
    from sampling_scenarios import sampling_input
    from unifi_mapper.diagnostics.ap_room.history import decode_event
    from unifi_mapper.diagnostics.ap_room.sampling import SampleEvaluator

    snapshots, target, policy = sampling_input('S01')
    midpoint = (snapshots[0].received_at.timestamp() + snapshots[1].received_at.timestamp()) / 2
    _, changes = decode_event(
        modern_event(
            'AP_CHANGED_CHANNELS',
            {
                'DEVICE': {'id': target},
                'CHANNEL': {'id': '6', 'name': '6', 'radio_band': 'ng'},
                'PREVIOUS_CHANNEL': {'id': '11', 'name': '11', 'radio_band': 'ng'},
            },
            timestamp=int(midpoint * 1000),
        ),
        'default',
        'device_alert',
        'device_alert:2g-change',
    )
    result = SampleEvaluator(policy).evaluate(snapshots[0], snapshots[1], target, changes=changes)
    five_ghz = [
        item
        for item in result.metrics
        if item.subject.band == '5GHz' and item.name == 'retry_attempt_ratio_percent'
    ]
    assert five_ghz
    assert all(item.validity == 'Valid' for item in five_ghz)


def test_admin_device_references_participate_in_matching_fingerprints():
    from unifi_mapper.diagnostics.ap_room.history import decode_event, event_identity

    one = modern_event(
        'MADE_CHANGES_ONE_SETTING_OBJECT',
        {},
        meta={'collection': 'wlanconf', 'id': 'wlan-id'},
        updates=[{'reference_collection': 'device', 'new_value': AP}],
    )
    two = {
        **one,
        'updates': [{'reference_collection': 'device', 'new_value': '02:00:00:00:01:02'}],
    }
    assert event_identity(one) != event_identity(two)
    _, changes = decode_event(one, 'default', 'admin_activity', 'admin_activity:setting')
    assert [item.owner_mac for item in changes] == [AP]
    unscoped = modern_event(
        'MADE_CHANGES_ONE_SETTING_OBJECT',
        {},
        meta={'collection': 'device', 'id': 'device-uuid', 'name': AP},
    )
    assert decode_event(unscoped, 'default', 'admin_activity', 'admin_activity:unknown') == (
        (),
        (),
    )
