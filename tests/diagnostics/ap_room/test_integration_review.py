"""Public-path regressions for integration review findings."""

import pytest
from tests.diagnostics.ap_room.collection_helpers import (
    AP,
    CLIENT,
    EPOCH,
    SWITCH,
    ManualClock,
    ScriptedReader,
    inventory,
)
from tests.diagnostics.ap_room.sampling_scenarios import sampling_case
from unifi_mapper.diagnostics.ap_room.request import AuditRequest
from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor


@pytest.mark.parametrize('address', ['02-AB-CD-EF-01-01', '02ab.cdef.0101', '02ABCDEF0101'])
async def test_normalized_inventory_identity_keeps_current_target_radios(address):
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {
                    'data': inventory(
                        mac=address,
                        radio_table_stats=[{'radio': 'na', 'channel': 36, 'cu_total': 10}],
                    )
                }
            ]
        },
    )
    report = await APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap='AP A'))
    assert report.target.mac == '02:ab:cd:ef:01:01'
    assert not any(finding.code == 'TARGET_NOT_IN_LATEST_SNAPSHOT' for finding in report.findings)
    assert report.sampling.current_radios[0]['radio'] == 'na'


@pytest.mark.parametrize('protocol_field', ['radio_proto', 'proto', 'protocol'])
async def test_controller_protocol_aliases_preserve_demonstrated_wifi7(protocol_field):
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
                            'is_wired': False,
                            'last_seen': EPOCH,
                            'radio': '6e',
                            protocol_field: 'be',
                        }
                    ]
                }
            ],
        },
    )
    report = await APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap='AP A'))
    assert report.clients.current_on_target == (CLIENT,)
    assert report.clients.wifi7_demonstrated_addresses == (CLIENT,)
    assert report.clients.records[0]['observations'][0]['protocol'] == 'be'


async def sampled_report(events):
    """Feed the reviewed sample pair through the real collector and public facade."""
    first, second = sampling_case('S01')['input']['snapshots']
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [
                {'_delay': 2, 'data': first['devices']},
                {'_delay': 2, 'data': second['devices']},
            ],
            'system-log/admin-activity': [{'data': events}],
        },
    )
    return await APRoomAuditor(reader=reader, clock=clock).run(
        AuditRequest(ap=AP, sample_seconds=100)
    )


@pytest.mark.parametrize(
    'owner,scope,affected_kind,reason,unaffected_kind',
    [
        (AP, {'radio': 'na'}, 'vap', 'radio_configuration_changed', 'switch_port'),
        (SWITCH, {'port_idx': 5}, 'switch_port', 'port_configuration_changed', 'vap'),
    ],
)
async def test_modern_admin_change_invalidates_only_its_structured_subject(
    owner, scope, affected_kind, reason, unaffected_kind
):
    report = await sampled_report(
        [
            {
                'id': 'modern-change',
                'timestamp': (EPOCH + 50) * 1000,
                'key': 'ADMIN_CHANGED_DEVICE',
                'parameters': {'device': {'mac': owner}, **scope},
            }
        ]
    )
    affected = [
        metric for metric in report.sampling.metrics if metric.subject.kind == affected_kind
    ]
    assert affected
    assert all(metric.validity == 'Unknown' and metric.reason == reason for metric in affected)
    assert all('admin_activity:modern-change' in metric.evidence_refs for metric in affected)
    assert any(
        metric.validity == 'Valid' and metric.subject.kind == unaffected_kind
        for metric in report.sampling.metrics
    )


@pytest.mark.parametrize('owner_field', ['mac', 'sw'])
async def test_no_id_changes_to_different_owners_remain_distinct(owner_field):
    report = await sampled_report(
        [
            {
                'time': EPOCH + 50,
                'key': 'DEVICE_CONFIG_CHANGED',
                owner_field: owner,
            }
            for owner in (AP, SWITCH)
        ]
    )
    assert len(report.history.records) == 2
    for kind, reason in (
        ('vap', 'radio_configuration_changed'),
        ('switch_port', 'port_configuration_changed'),
    ):
        metrics = [metric for metric in report.sampling.metrics if metric.subject.kind == kind]
        assert metrics
        assert all(metric.validity == 'Unknown' and metric.reason == reason for metric in metrics)


async def test_no_id_visits_preserve_supported_client_and_ap_address_aliases():
    other_client = '02:00:00:00:03:02'
    other_ap = '02:00:00:00:01:02'
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [
                {
                    'data': [
                        {
                            'time': EPOCH - 10,
                            'key': 'EVT_WU_Connected',
                            'clientMacAddress': client,
                            'apMacAddress': ap,
                        }
                        for client, ap in ((CLIENT, AP), (other_client, AP), (CLIENT, other_ap))
                    ]
                }
            ],
        },
    )
    report = await APRoomAuditor(reader=reader, clock=clock).run(
        AuditRequest(ap=AP, include_clients=(CLIENT,))
    )
    assert report.clients.recent_visitors == (CLIENT, other_client)
    assert len(report.history.records) == 3
    observed_aps = {
        observation['ap_mac']
        for row in report.clients.records
        if row['mac'] == CLIENT
        for observation in row['observations']
    }
    assert observed_aps == {AP, other_ap}


@pytest.mark.parametrize(
    'first_scope,second_scope',
    [
        ({'radio_from': 'na'}, {'radio_from': '6e'}),
        ({'band_from': 'na'}, {'band_from': '6e'}),
        ({'proto_from': 'ax'}, {'proto_from': 'be'}),
    ],
)
async def test_no_id_roams_preserve_distinct_role_capability_evidence(first_scope, second_scope):
    clock = ManualClock()
    reader = ScriptedReader(
        clock,
        {
            'stat/device': [{'data': inventory()}],
            'stat/event': [
                {
                    'data': [
                        {
                            'time': EPOCH - 10,
                            'key': 'EVT_WU_Roam',
                            'user': CLIENT,
                            'ap_from': AP,
                            'ap_to': '02:00:00:00:01:02',
                            **scope,
                        }
                        for scope in (first_scope, second_scope)
                    ]
                }
            ],
        },
    )
    report = await APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap=AP))
    assert len(report.history.records) == 2
    if 'proto_from' in second_scope:
        assert report.clients.wifi7_demonstrated_addresses == (CLIENT,)
    else:
        assert report.clients.demonstrated_recent_visitor_count == 1
