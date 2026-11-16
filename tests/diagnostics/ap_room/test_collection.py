"""Real collector ordering, ownership, normalization, and deadline contracts."""

from collection_helpers import AP, CLIENT, ManualClock, ScriptedReader, inventory, source
from unifi_mapper.diagnostics.ap_room.collector import AuditCollector
from unifi_mapper.diagnostics.ap_room.request import AuditRequest


async def test_snapshot_collects_static_sources_and_owns_client_evidence():
    clock = ManualClock()
    client = {
        'mac': CLIENT,
        'ap_mac': AP,
        'is_wired': False,
        'radio': 'na',
        'proto': 'ax',
        'last_seen': 1793275200,
        'signal': -55,
        'x_authkey': 'fixture-secret',
    }
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [{'data': [client]}],
            'rest/wlanconf': [{'data': [{'_id': 'wlan-a', 'name': 'Home', 'enabled': True}]}],
            'stat/sysinfo': [{'data': [{'version': '9.0.0'}]}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert evidence.clients[0].mac == CLIENT
    assert evidence.clients[0].ap_mac == AP
    assert evidence.clients[0].evidence_refs == (f'clients:{CLIENT}',)
    assert evidence.wlans[0]['name'] == 'Home'
    assert evidence.records['sysinfo'][0]['version'] == '9.0.0'
    assert source(evidence, 'clients').records == 1
    assert 'x_authkey' not in evidence.clients[0].raw
    assert evidence.sanitised_paths
    client['radio'] = '6e'
    assert evidence.clients[0].raw['radio'] == 'na'
    assert not clock.sleeps
    assert sum(query.path == 'stat/device' for query, _, _ in reader.calls) == 1


async def test_sample_due_is_measured_from_baseline_receipt_and_uses_one_shared_pair():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'_delay': 8, 'data': inventory()},
                {'_delay': 2, 'data': inventory(name='Renamed AP', last_seen=1793275240)},
            ],
            'stat/sta': [{'_delay': 5, 'data': []}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    captures = [
        (query, started) for query, started, _ in reader.calls if query.path == 'stat/device'
    ]
    assert len(captures) == 2
    assert captures[1][1] == 38
    assert evidence.capture.due_at.timestamp() == 1793275238
    assert evidence.capture.started_device_snapshots == 2
    assert evidence.capture.accepted_device_snapshots == 2
    assert evidence.snapshots[1].devices[0]['name'] == 'Renamed AP'
    assert evidence.target.mac == AP
    assert f'followup:{AP}' in {ref.id for ref in evidence.evidence}


async def test_query_budget_reserves_the_single_followup_before_optional_reads():
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': inventory()},
                {'data': inventory(last_seen=1793275230)},
            ]
        },
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(max_queries=2)).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    assert len(reader.calls) == 2
    assert len(evidence.snapshots) == 2
    assert source(evidence, 'clients').stop_reason == 'query_limit'


async def test_slow_baseline_does_not_silently_shorten_the_requested_interval():
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'_delay': 60, 'data': inventory()}]})
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    assert len(evidence.snapshots) == 1
    assert source(evidence, 'followup_devices').stop_reason == 'insufficient_budget'
    assert not clock.sleeps


async def test_retained_client_limit_prioritizes_target_and_explicit_clients():
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    clock = ManualClock()
    other = {'mac': '02:00:00:00:03:02', 'ap_mac': '02:00:00:00:01:02'}
    own = {'mac': CLIENT, 'ap_mac': AP}
    reader = ScriptedReader(
        clock, {'stat/device': [{'data': inventory()}], 'stat/sta': [{'data': [other, own]}]}
    )
    evidence = await AuditCollector(reader, clock, AuditPolicy(max_clients=1)).collect(
        AuditRequest(ap='AP A'),
        85,
    )
    assert [client.mac for client in evidence.clients] == [CLIENT]
    assert len(evidence.records['clients']) == 1
    assert source(evidence, 'clients').status == 'Partial'
    assert source(evidence, 'clients').retained == 1
    assert source(evidence, 'clients').records == 2
    assert 'client_limit' in source(evidence, 'clients').reasons


async def test_read_deadline_preserves_an_immutable_prefix_and_admits_no_next_read():
    import pytest

    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [{'_delay': 90, 'data': [{'mac': CLIENT, 'ap_mac': AP}]}],
        },
    )
    collector = AuditCollector(reader, clock)
    with pytest.raises(TimeoutError):
        await collector.collect(AuditRequest(ap='AP A'), 85)
    assert collector.accepted is not None
    assert not collector.accepted.clients
    assert len(reader.calls) == 2
    assert source(collector.accepted, 'clients').stop_reason == 'deadline'


async def test_cancellation_during_static_read_preserves_baseline_without_more_admission():
    import asyncio
    import pytest

    clock = ManualClock()
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def wait_reply(query):
        entered.set()
        await blocked.wait()
        return {'data': [{'mac': CLIENT}]}

    reader = ScriptedReader(
        clock, {'stat/device': [{'data': inventory()}], 'stat/sta': [wait_reply]}
    )
    collector = AuditCollector(reader, clock)
    task = asyncio.create_task(collector.collect(AuditRequest(ap='AP A'), 85))
    await entered.wait()
    prefix = collector.accepted
    assert prefix is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    blocked.set()
    assert collector.accepted is prefix
    assert not prefix.clients
    assert len(reader.calls) == 2


async def test_inventory_attachment_and_ports_preserve_explicit_owners():
    from collection_helpers import SWITCH

    clock = ManualClock()
    rows = inventory(uplink={'uplink_mac': SWITCH, 'uplink_remote_port': 5, 'type': 'wire'})
    rows.append(
        {
            'mac': SWITCH,
            'type': 'usw',
            'port_table': [
                {'port_idx': 5, 'speed': 1000, 'poe_power': '7.0', 'up': True},
            ],
        }
    )
    reader = ScriptedReader(clock, {'stat/device': [{'data': rows}]})
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert evidence.ports[0]['owner_mac'] == SWITCH
    assert evidence.attachments[0]['owner_mac'] == AP
    assert evidence.attachments[0]['uplink_mac'] == SWITCH
    assert evidence.ports[0]['evidence_refs'] == (f'baseline:{SWITCH}',)


async def test_comparison_collects_documented_integration_capabilities_for_attachment_only():
    from collection_helpers import SWITCH

    clock = ManualClock()
    rows = inventory(uplink={'uplink_mac': SWITCH, 'uplink_remote_port': 5})
    rows.append({'mac': SWITCH, 'type': 'usw'})
    detail = {
        'id': 'switch-id',
        'macAddress': SWITCH,
        'interfaces': {
            'ports': [{'idx': 5, 'maxSpeedMbps': 2500}],
        },
    }
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': rows}],
            'stat/sysinfo': [{'data': [{'version': '9.0.0'}]}],
            'v1/info': [{'applicationVersion': '9.0.0'}],
            'v1/sites': [{'data': [{'id': 'site-id', 'internalReference': 'default'}]}],
            'v1/sites/site-id/devices': [
                {
                    'data': [
                        {'id': 'ap-id', 'macAddress': AP},
                        {'id': 'switch-id', 'macAddress': SWITCH},
                        {'id': 'other', 'macAddress': '02:00:00:00:09:09'},
                    ]
                }
            ],
            'v1/sites/site-id/devices/ap-id': [{'id': 'ap-id', 'macAddress': AP}],
            'v1/sites/site-id/devices/switch-id': [detail],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', compare_model='U7-Pro'),
        85,
    )
    assert (
        evidence.records[f'integration_device:{SWITCH}']['interfaces']['ports'][0]['maxSpeedMbps']
        == 2500
    )
    assert evidence.controller['network_version'] == '9.0.0'
    assert source(evidence, 'integration_info').status == 'Complete'
    assert not any(query.path.endswith('/other') for query, _, _ in reader.calls)
    assert all(
        query.namespace == 'integration'
        for query, _, _ in reader.calls
        if query.source_id.startswith('integration')
    )


async def test_unavailable_integration_preserves_legacy_evidence():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'v1/info': [{'_status': 'Unknown', '_http': 403, '_error': 'API key required'}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', compare_model='U7-Pro'),
        85,
    )
    assert evidence.target.mac == AP
    assert source(evidence, 'integration_info').status == 'Unknown'
    assert source(evidence, 'integration_info').http_status == 403
    assert not any(query.path == 'v1/sites' for query, _, _ in reader.calls)
    assert source(evidence, 'alarms').status == 'Complete'


async def test_duplicate_inventory_rows_share_one_normalized_proof_reference():
    clock = ManualClock()
    row = inventory(mac=AP.upper().replace(':', '-'))[0]
    reader = ScriptedReader(clock, {'stat/device': [{'data': [row, dict(row)]}]})
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    refs = [ref.id for ref in evidence.evidence if ref.source_id == 'baseline_devices']
    assert refs == [f'baseline:{AP}']
    assert len(evidence.snapshots[0].devices) == 1
    assert source(evidence, 'baseline_devices').records == 2
    assert source(evidence, 'baseline_devices').unique == 1


async def test_conflicting_target_identity_is_rejected_even_when_only_one_name_matches():
    import pytest
    from unifi_mapper.core.utils.errors import ToolError

    clock = ManualClock()
    rows = inventory() + inventory(name='Different AP')
    reader = ScriptedReader(clock, {'stat/device': [{'data': rows}]})
    with pytest.raises(ToolError, match='Conflicting'):
        await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert len(reader.calls) == 1


async def test_baseline_response_after_deadline_is_not_accepted():
    import pytest

    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'_delay': 90, 'data': inventory()}]})
    collector = AuditCollector(reader, clock)
    with pytest.raises(TimeoutError):
        await collector.collect(AuditRequest(ap='AP A'), 85)
    assert collector.accepted is None
    assert len(reader.calls) == 1


async def test_followup_identical_duplicates_do_not_create_ambiguous_sample_owners():
    clock = ManualClock()
    row = inventory(last_seen=1793275230)[0]
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': inventory()},
                {'data': [row, dict(row)]},
            ]
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    assert len(evidence.snapshots[1].devices) == 1
    assert source(evidence, 'followup_devices').records == 2
    assert source(evidence, 'followup_devices').unique == 1


async def test_integration_detail_must_match_the_requested_device_identity():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'v1/info': [{'applicationVersion': '9.0.0'}],
            'v1/sites': [{'data': [{'id': 'site-id', 'internalReference': 'default'}]}],
            'v1/sites/site-id/devices': [{'data': [{'id': 'ap-id', 'macAddress': AP}]}],
            'v1/sites/site-id/devices/ap-id': [{'id': 'ap-id', 'macAddress': '02:00:00:00:99:99'}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', compare_model='U7-Pro'),
        85,
    )
    assert f'integration_device:{AP}' not in evidence.records
    assert source(evidence, f'integration_device:{AP}').stop_reason == 'identity_mismatch'


async def test_oversized_numeric_client_measurement_is_unknown_without_losing_other_fields():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [
                {
                    'data': [
                        {
                            'mac': CLIENT,
                            'ap_mac': AP,
                            'signal': 10**400,
                            'radio': 'na',
                            'tx_rate': False,
                        }
                    ]
                }
            ],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert evidence.clients[0].signal is None
    assert evidence.clients[0].tx_rate is None
    assert evidence.clients[0].band == 'na'


async def test_response_site_pins_identity_and_wrong_site_followup_is_not_accepted():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'_site': 'site-a', 'data': inventory()},
                {'_site': 'site-b', 'data': inventory()},
            ]
        },
    )
    evidence = await AuditCollector(reader, clock).collect(
        AuditRequest(ap='AP A', sample_seconds=30),
        95,
    )
    assert evidence.target.site == 'site-a'
    assert len(evidence.snapshots) == 1
    assert evidence.capture.accepted_device_snapshots == 1
    assert 'source_site_mismatch' in source(evidence, 'followup_devices').reasons


async def test_S11_shared_pair_survives_optional_socket_timeout_and_incomplete_history():
    from sampling_scenarios import sampling_case
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy
    from unifi_mapper.diagnostics.ap_room.sampling import SampleEvaluator

    data = sampling_case('S11')['input']
    first, second = data['snapshots']
    admin = data['history']['admin_activity_pages'][0]
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'_delay': 2, 'data': first['devices']},
                {'_delay': 2, 'data': second['devices']},
            ],
            'stat/health': [{'_delay': 10, '_status': 'Unknown', '_error': 'socket timed out'}],
            'stat/event': [{'data': rows} for rows in data['history']['stat_event_pages']],
            'system-log/admin-activity': [
                {'data': admin},
                {
                    'data': [
                        {**row, '_id': row['_id'] + '-older', 'timestamp': row['timestamp'] - 1000}
                        for row in admin
                    ]
                },
            ],
        },
    )
    policy = AuditPolicy(history_page_size=2, max_history_pages=2)
    evidence = await AuditCollector(reader, clock, policy).collect(
        AuditRequest(ap=AP, sample_seconds=100),
        170,
    )
    assert evidence.capture.started_device_snapshots == 2
    assert evidence.capture.accepted_device_snapshots == 2
    captures = [start for query, start, _ in reader.calls if query.path == 'stat/device']
    assert captures == [0, 102]
    assert source(evidence, 'health').status == 'Unknown'
    assert source(evidence, 'stat_event').stop_reason == 'repeated_page'
    assert source(evidence, 'admin_activity').stop_reason == 'page_limit'
    assert all(
        item.matching == item.retained for item in evidence.sources if item.kind == 'history'
    )
    result = SampleEvaluator(policy).evaluate(
        evidence.snapshots[0],
        evidence.snapshots[1],
        AP,
        changes=evidence.changes,
    )
    assert any(
        metric.validity == 'Valid' and metric.subject.kind == 'vap' for metric in result.metrics
    )
    assert any(
        metric.validity == 'Valid' and metric.subject.kind == 'switch_port'
        for metric in result.metrics
    )


async def test_ipv6_selector_compares_normalized_addresses_without_name_fallback():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {
                    'data': inventory(
                        ip='2001:0db8:0000:0000:0000:0000:0000:0011',
                    )
                }
            ]
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='2001:db8::11'), 85)
    assert evidence.target.mac == AP


async def test_unadopted_ap_is_not_a_selected_audit_target():
    import pytest
    from unifi_mapper.core.utils.errors import ToolError

    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': inventory(adopted=False)}]})
    with pytest.raises(ToolError):
        await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert len(reader.calls) == 1


async def test_optional_static_read_failure_preserves_typed_successful_sources():
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'rest/wlanconf': [{'data': 'invalid'}],
            'rest/networkconf': [{'data': [{'name': 'Home LAN', 'vlan': 10}]}],
            'apgroups': [{'_status': 'Unknown', '_http': 404, '_error': 'unsupported'}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert source(evidence, 'wlans').stop_reason == 'malformed_envelope'
    assert source(evidence, 'ap_groups').status == 'Unknown'
    assert evidence.networks[0]['vlan'] == 10


async def test_cancellation_during_interval_wait_admits_no_followup():
    import asyncio
    import pytest

    entered = asyncio.Event()

    class WaitingClock(ManualClock):
        async def sleep_until(self, when):
            entered.set()
            await asyncio.Event().wait()

    clock = WaitingClock()
    reader = ScriptedReader(clock)
    collector = AuditCollector(reader, clock)
    task = asyncio.create_task(collector.collect(AuditRequest(ap='AP A', sample_seconds=30), 95))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert collector.accepted.capture.started_device_snapshots == 1
    assert len([query for query, _, _ in reader.calls if query.path == 'stat/device']) == 1


async def test_cancellation_during_followup_keeps_the_immutable_baseline():
    import asyncio
    import pytest

    clock = ManualClock()
    entered = asyncio.Event()

    async def blocked_followup(query):
        entered.set()
        await asyncio.Event().wait()

    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'data': inventory()},
                blocked_followup,
            ]
        },
    )
    collector = AuditCollector(reader, clock)
    task = asyncio.create_task(collector.collect(AuditRequest(ap='AP A', sample_seconds=30), 95))
    await entered.wait()
    prefix = collector.accepted
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert collector.accepted is prefix
    assert prefix.capture.started_device_snapshots == 2
    assert prefix.capture.accepted_device_snapshots == 1
    assert reader.calls[-1][0].source_id == 'followup_devices'


async def test_conflicting_client_rows_do_not_prove_capability_in_either_order():
    from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor

    wireless = {
        'mac': CLIENT,
        'ap_mac': AP,
        'last_seen': 1793275200,
        'is_wired': False,
        'radio': '6e',
        'radio_proto': 'be',
    }
    wired = {**wireless, 'is_wired': True, 'radio': 'na', 'radio_proto': 'ax'}
    results = []
    for rows in ([wireless, wired], [wired, wireless]):
        clock = ManualClock()
        reader = ScriptedReader(
            clock,
            {
                'stat/device': [{'data': inventory()}],
                'stat/sta': [{'data': rows}],
            },
        )
        request = AuditRequest(ap='AP A', include_clients=(CLIENT,))
        collector = AuditCollector(reader, clock)
        evidence = await collector.collect(request, 85)
        client = evidence.clients[0]
        assert client.wired is None
        assert client.band is None
        assert client.protocol is None
        assert client.raw['observation_conflict'] is True
        assert set(client.raw['conflicting_fields']) >= {'wired', 'band', 'protocol'}
        assert 'client_observation_conflict' in source(evidence, 'clients').reasons
        clock = ManualClock()
        reader = ScriptedReader(
            clock,
            {
                'stat/device': [{'data': inventory()}],
                'stat/sta': [{'data': rows}],
            },
        )
        report = await APRoomAuditor(reader=reader, clock=clock).run(request)
        assert report.clients.current_on_target == ()
        assert report.clients.wifi7_demonstrated_addresses == ()
        six_ghz = next(
            item
            for item in report.clients.requirements
            if item.key.endswith('.six_ghz_demonstrated')
        )
        assert six_ghz.status == 'Unknown'
        results.append(report.to_json_dict())
    assert results[0] == results[1]


async def test_identical_client_rows_are_deduplicated_without_a_false_limit_gap():
    clock = ManualClock()
    client = {
        'mac': CLIENT,
        'ap_mac': AP,
        'last_seen': 1793275200,
        'is_wired': False,
        'radio': '6e',
        'radio_proto': 'be',
    }
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [{'data': [client, dict(client)]}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    assert len(evidence.clients) == 1
    assert evidence.clients[0].band == '6e'
    assert source(evidence, 'clients').status == 'Complete'
    assert source(evidence, 'clients').records == 2
    assert source(evidence, 'clients').unique == 1
    assert 'client_limit' not in source(evidence, 'clients').reasons


async def test_wired_conflict_alone_cannot_leave_common_radio_fields_as_positive_proof():
    clock = ManualClock()
    client = {
        'mac': CLIENT,
        'ap_mac': AP,
        'last_seen': 1793275200,
        'is_wired': False,
        'radio': '6e',
        'radio_proto': 'be',
        'mlo': True,
    }
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/sta': [{'data': [client, {**client, 'is_wired': True}]}],
        },
    )
    evidence = await AuditCollector(reader, clock).collect(AuditRequest(ap='AP A'), 85)
    observed = evidence.clients[0]
    assert (observed.wired, observed.band, observed.protocol, observed.mlo) == (None,) * 4
