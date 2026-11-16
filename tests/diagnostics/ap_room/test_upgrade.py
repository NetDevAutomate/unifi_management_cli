"""Hardware facts never imply measured gains or an automatic purchase."""

import pytest
from datetime import datetime, timezone
from tests.diagnostics.ap_room.upgrade_helpers import assert_case_expected, evaluate_case


@pytest.mark.parametrize(
    'case_id',
    [
        'upgrade-04-u6-to-u7-hardware-tradeoff',
        'upgrade-05-unknown-candidate-is-not-fuzzy-matched',
        'upgrade-14-eight-day-old-wan-reference',
        'upgrade-15-same-currency-price-exceeds-budget',
        'upgrade-16-currency-mismatch-withholds-price-arithmetic',
    ],
)
def test_hardware_comparison_cases(case_id):
    assert_case_expected(case_id, evaluate_case(case_id))


@pytest.mark.parametrize(
    ('mutate', 'expected'),
    [
        (lambda value: value.pop('price'), 'NotAssessed'),
        (lambda value: value.pop('budget'), 'InsufficientEvidence'),
        (lambda value: value['budget'].update(amount_minor=20000), 'WithinBudget'),
        (lambda value: value['price'].update(shipping_included=None), 'ExceedsBudget'),
    ],
)
def test_value_context_preserves_unknown_totals(mutate, expected):
    def change(value):
        value['price']['shipping_included'] = True
        mutate(value)

    result = evaluate_case('upgrade-15-same-currency-price-exceeds-budget', change)
    assert result.facts['value_context'] == expected
    assert {goal.goal for goal in result.goals} == {'speed', 'coverage', 'reliability', 'value'}


def test_quote_below_budget_with_unknown_delivery_is_not_a_delivered_total():
    def change(value):
        value['budget']['amount_minor'] = 20000

    result = evaluate_case('upgrade-15-same-currency-price-exceeds-budget', change)
    assert result.facts['value_context'] == 'InsufficientEvidence'
    assert result.facts['delivery_cost_known'] is False


def controller_evidence(*, extra_switch=None, installation=None):
    """Use controller-shaped records, independent of the semantic case fixtures."""
    from unifi_mapper.diagnostics.ap_room.evidence import (
        AuditEvidence,
        DeviceSnapshot,
        EvidenceRef,
        Subject,
        TargetIdentity,
    )
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest

    now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
    target = {
        'mac': '02:00:00:00:00:01',
        'type': 'uap',
        'model': 'U6-Pro',
        'state': 1,
        'last_seen': now.timestamp(),
        'uplink': {'uplink_mac': '02:00:00:00:00:10', 'uplink_remote_port': 8},
    }
    switch = {
        'mac': '02:00:00:00:00:10',
        'type': 'usw',
        'state': 1,
        'last_seen': now.timestamp(),
        'uplink': {'uplink_mac': '02:00:00:00:00:20'},
        'port_table': [{'port_idx': 8, 'portconf_id': 'p1', 'speed': 1000}],
        'port_overrides': [{'port_idx': 8, 'autoneg': True}],
        **(extra_switch or {}),
    }
    gateway = {'mac': '02:00:00:00:00:20', 'type': 'udm', 'state': 1, 'last_seen': now.timestamp()}
    rows = (target, switch, gateway)
    snapshot = DeviceSnapshot(
        id='baseline',
        site='test-site',
        requested_at=now,
        received_at=now,
        requested_monotonic=1,
        received_monotonic=2,
        devices=rows,
        source_id='baseline_devices',
    )
    return AuditEvidence(
        request=AuditRequest(ap=target['mac'], compare_model='U7-Pro', installation=installation),
        target=TargetIdentity(site='test-site', mac=target['mac'], model='U6-Pro'),
        snapshots=(snapshot,),
        profiles=({'_id': 'p1', 'autoneg': False, 'speed': 1000, 'forward': 'all'},),
        networks=({'_id': 'n1', 'vlan': 20},),
        wlans=(
            {
                '_id': 'w1',
                'enabled': True,
                'wlan_bands': ['5g', '6g'],
                'ap_group_ids': ['g1'],
                'networkconf_id': 'n1',
                'pmf_mode': 'required',
                'wpa3_support': True,
                'wpa3_transition': False,
                'security': 'wpapsk',
            },
        ),
        ap_groups=({'_id': 'g1', 'device_macs': ['02:00:00:00:00:01']},),
        controller={'network_version': '8.0.28', 'country_code': 'GB'},
        records={
            'integration_device:02:00:00:00:00:10': {
                'interfaces': {'ports': [{'idx': 8, 'maxSpeedMbps': 2500}]}
            },
            'health': [
                {
                    'subsystem': 'www',
                    'speedtest_lastrun': now.timestamp() - 691200,
                    'speedtest_status': 'Success',
                    'xput_down': '1100',
                    'xput_up': '100',
                }
            ],
        },
        evidence=(
            *(
                EvidenceRef(
                    id=f'baseline:{row["mac"]}',
                    source_id='baseline_devices',
                    subject=Subject(kind='device', owner_mac=row['mac'], site='test-site'),
                )
                for row in rows
            ),
            EvidenceRef(
                id='integration_device:02:00:00:00:00:10:object',
                source_id='integration_device:02:00:00:00:00:10',
                subject=Subject(kind='integration', site='test-site'),
            ),
        ),
    )


def test_controller_adapter_uses_explicit_port_capability_and_real_profile_precedence():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence()
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(from_audit_evidence(evidence))
    assert result.facts['local_port_max_mbps'] == 2500
    assert result.facts['effective_autoneg_source'] == 'override'
    assert result.facts['effective_autoneg'] is True
    assert result.facts['wan_age_seconds'] == 691200
    assert result.facts['recorded_down_mbps'] == 1100
    from tests.diagnostics.ap_room.upgrade_helpers import requirement

    assert requirement(result, 'replacement_ap_membership').status == 'NotMet'
    assert requirement(result, 'power_supply_family').status == 'Unknown'


def test_controller_adapter_keeps_missing_or_stale_switch_facts_unknown():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence(extra_switch={'state': 0})
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(from_audit_evidence(evidence))
    assert requirement(result, 'multigig_configuration').status == 'Unknown'
    assert requirement(result, 'multigig_port_capable').status == 'Unknown'


def test_controller_adapter_does_not_decode_opaque_speed_bits():
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'port_table': [{'port_idx': 8, 'speed': 1000, 'speed_caps': 65535}],
        }
    ).model_copy(update={'records': {}})
    result = from_audit_evidence(evidence)
    assert result.attachment.local_port_max_mbps is None


def test_intent_firmware_is_explicitly_caller_supplied():
    from unifi_mapper.diagnostics.ap_room.request import InstallationIntent
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(installation=InstallationIntent(candidate_firmware='9.1.2'))
    normalized = from_audit_evidence(evidence)
    assert normalized.candidate_firmware == '9.1.2'
    assert normalized.firmware_source == 'caller'


def test_controller_vlan_path_checks_both_access_and_switch_uplink_ports():
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'uplink': {'uplink_mac': '02:00:00:00:00:20', 'port_idx': 16},
            'port_table': [
                {'port_idx': 8, 'portconf_id': 'p1'},
                {'port_idx': 16, 'portconf_id': 'p1'},
            ],
        }
    )
    normalized = from_audit_evidence(evidence)
    assert normalized.wlans[0].vlan_path.complete is True
    assert normalized.wlans[0].vlan_path.carried_vlans == (20,)
    assert normalized.topology_edges


def test_missing_uplink_vlan_settings_keep_the_path_unknown():
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    normalized = from_audit_evidence(controller_evidence())
    assert normalized.wlans[0].vlan_path.complete is False


def test_profile_disabled_power_takes_precedence_over_port_telemetry():
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'port_table': [{'port_idx': 8, 'portconf_id': 'p1', 'poe_enable': True}],
        }
    ).model_copy(
        update={
            'profiles': (FrozenJSON({'_id': 'p1', 'poe_mode': 'off'}),),
        }
    )
    normalized = from_audit_evidence(evidence)
    assert normalized.attachment.poe_enabled is False


def test_normalized_power_projection_requires_explicit_matching_boundaries():
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'total_max_power': 100,
            'total_max_power_boundary': 'PSE',
            'port_table': [
                {
                    'port_idx': 8,
                    'poe_enable': True,
                    'poe_power': '10',
                    'poe_power_boundary': 'PSE',
                    'poe_max_power': 30,
                    'poe_max_power_boundary': 'PSE',
                },
                {
                    'port_idx': 9,
                    'poe_enable': True,
                    'poe_power': '70',
                    'poe_power_boundary': 'PSE',
                },
            ],
        }
    )
    request = evidence.request.model_copy(update={'compare_model': 'TEST-AP'})
    records = evidence.records.to_dict()
    records['integration_device:02:00:00:00:00:10']['interfaces']['ports'][0]['supplyFamily'] = (
        'TEST-SUPPLY-A'
    )
    evidence = evidence.model_copy(update={'request': request, 'records': FrozenJSON(records)})
    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'accepted_supply_families': ['TEST-SUPPLY-A'],
                    'minimum_network_version': '1.0.0',
                    'reserved_power': {'watts': 21, 'boundary': 'PSE'},
                }
            ],
        }
    )
    result = UpgradeEvaluator(catalogue).evaluate(from_audit_evidence(evidence))
    assert result.facts['reclaimed_w'] == 10
    assert result.facts['projected_total_w'] == 91
    assert result.facts['projected_remaining_w'] == 9


def test_unlabelled_power_observations_are_visible_without_a_projection():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'total_max_power': 100,
            'port_table': [{'port_idx': 8, 'poe_enable': True, 'poe_power': '10'}],
        }
    )
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(from_audit_evidence(evidence))
    assert result.facts['observed_old_ap_power_w'] == 10
    assert result.facts['observed_total_power_w'] == 10
    assert result.facts['projected_total_w'] is None


def test_comparison_reports_an_explicit_destination_path_without_speed_prediction():
    from unifi_mapper.diagnostics.ap_room.attachment import TopologyEdge
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    input_value = UpgradeInput(
        current_ap_mac='02:00:00:00:00:01',
        candidate_model='U7-Pro',
        lan_destination='02:00:00:00:00:02',
        topology_edges=(
            TopologyEdge(child_mac='02:00:00:00:00:01', parent_mac='02:00:00:00:00:10'),
            TopologyEdge(child_mac='02:00:00:00:00:02', parent_mac='02:00:00:00:00:10'),
        ),
    )
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(input_value)
    assert result.facts['destination_path_complete'] is True
    assert result.facts['destination_path'] == (
        '02:00:00:00:00:01',
        '02:00:00:00:00:10',
        '02:00:00:00:00:02',
    )
    assert 'predicted_throughput' not in result.model_dump_json()


def test_physical_installation_requires_a_verified_rule_and_caller_intent():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest, InstallationIntent
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'supported_mountings': ['ceiling'],
                    'supported_environments': ['indoor'],
                }
            ],
        }
    )
    request = AuditRequest(
        ap='AP',
        compare_model='TEST-AP',
        installation=InstallationIntent(mounting='wall', environment='indoor'),
    )
    result = UpgradeEvaluator(catalogue).evaluate(UpgradeInput(), request)
    assert requirement(result, 'mounting_compatibility').status == 'NotMet'
    assert requirement(result, 'environment_compatibility').status == 'Met'
    assert result.facts['physical_setting_source'] == 'caller'
    unknown = UpgradeEvaluator(catalogue).evaluate(UpgradeInput(candidate_model='TEST-AP'))
    assert requirement(unknown, 'mounting_compatibility').status == 'Unknown'


def test_vendor_catalogue_does_not_invent_missing_mounting_rules():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest, InstallationIntent
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    result = UpgradeEvaluator(BundledCatalogue()).evaluate(
        UpgradeInput(),
        AuditRequest(
            ap='AP', compare_model='U7-Pro', installation=InstallationIntent(mounting='ceiling')
        ),
    )
    assert requirement(result, 'mounting_compatibility').status == 'Unknown'


def test_stale_target_cannot_establish_the_current_replacement_port():
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence()
    rows = [row.to_dict() for row in evidence.snapshots[0].devices]
    rows[0]['state'] = 0
    snapshot = evidence.snapshots[0].model_copy(
        update={'devices': tuple(FrozenJSON(row) for row in rows)}
    )
    normalized = from_audit_evidence(evidence.model_copy(update={'snapshots': (snapshot,)}))
    assert normalized.attachment.current_ap_attachment_confirmed is None


def test_offline_mesh_record_is_historical_evidence_not_a_current_child():
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence()
    rows = list(evidence.snapshots[0].devices)
    rows.append(
        FrozenJSON(
            {
                'mac': '02:00:00:00:00:31',
                'type': 'uap',
                'state': 0,
                'last_seen': '2026-10-28T12:00:00Z',
                'uplink': {'type': 'wireless', 'uplink_mac': '02:00:00:00:00:01'},
            }
        )
    )
    snapshot = evidence.snapshots[0].model_copy(update={'devices': tuple(rows)})
    normalized = from_audit_evidence(evidence.model_copy(update={'snapshots': (snapshot,)}))
    assert normalized.mesh.current_edges == ()
    assert normalized.mesh.inventory_status == 'Unknown'


def test_observed_wired_destination_joins_the_same_bounded_topology():
    from unifi_mapper.diagnostics.ap_room.evidence import ClientObservation
    from unifi_mapper.diagnostics.ap_room.request import InstallationIntent
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(
        installation=InstallationIntent(lan_destination='02:00:00:00:00:aa')
    )
    client = ClientObservation(
        site='test-site',
        mac='02:00:00:00:00:aa',
        wired=True,
        active=True,
        observed_at=evidence.snapshots[0].received_at,
        raw={'sw_mac': '02:00:00:00:00:10', 'sw_port': 9},
    )
    normalized = from_audit_evidence(evidence.model_copy(update={'clients': (client,)}))
    assert any(edge.child_mac == client.mac for edge in normalized.topology_edges)


def test_direct_evaluator_respects_explicit_installation_request_fields():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest, InstallationIntent
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    result = UpgradeEvaluator(BundledCatalogue()).evaluate(
        UpgradeInput(candidate_model='U7-Pro'),
        AuditRequest(ap='AP', installation=InstallationIntent(candidate_firmware='1.2.3')),
    )
    assert result.facts['candidate_firmware'] == '1.2.3'
    assert result.facts['candidate_firmware_source'] == 'caller'


def test_overflowing_raw_power_total_is_unknown_without_crashing_the_audit():
    from unifi_mapper.diagnostics.ap_room.upgrade import from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'port_table': [
                {
                    'port_idx': 8,
                    'poe_enable': True,
                    'poe_power': 1e308,
                    'poe_power_boundary': 'PSE',
                },
                {
                    'port_idx': 9,
                    'poe_enable': True,
                    'poe_power': 1e308,
                    'poe_power_boundary': 'PSE',
                },
            ],
        }
    )
    result = from_audit_evidence(evidence)
    assert result.power.observed_total is None
    assert result.power_observations['observed_total_power_w'] is None


def test_controller_port_identity_conflict_never_reclaims_the_other_devices_draw():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence(
        extra_switch={
            'total_max_power': 100,
            'total_max_power_boundary': 'PSE',
            'port_table': [
                {
                    'port_idx': 8,
                    'poe_enable': True,
                    'poe_power': 10,
                    'poe_power_boundary': 'PSE',
                    'connected_device_mac': '02:00:00:00:00:bb',
                }
            ],
        }
    )
    evidence = evidence.model_copy(
        update={'request': evidence.request.model_copy(update={'compare_model': 'TEST-AP'})}
    )
    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'reserved_power': {'watts': 21, 'boundary': 'PSE'},
                }
            ],
        }
    )
    normalized = from_audit_evidence(evidence)
    assert normalized.attachment.current_ap_attachment_confirmed is None
    assert normalized.power.old_ap_draw is None
    assert normalized.power_observations['observed_old_ap_power_w'] is None
    assert all(edge.child_mac != evidence.target.mac for edge in normalized.topology_edges)
    result = UpgradeEvaluator(catalogue).evaluate(normalized)
    for key in ('replacement_draw_reclaim', 'power_budget_projection'):
        result_atom = requirement(result, key)
        assert result_atom.status == 'Unknown'
        assert result_atom.reason == 'ATTACHMENT_IDENTITY_CONFLICT'
    assert result.facts['reclaimed_w'] is None
    assert result.facts['projected_total_w'] is None


def test_conflicting_duplicate_controller_wlans_are_order_independent_unknowns():
    from tests.diagnostics.ap_room.upgrade_helpers import feature
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence()
    enabled = evidence.wlans[0]
    disabled = FrozenJSON({**enabled.to_dict(), 'enabled': False})
    results = []
    for rows in ((enabled, disabled), (disabled, enabled)):
        normalized = from_audit_evidence(evidence.model_copy(update={'wlans': rows}))
        assert len(normalized.wlans) == 1
        assert normalized.wlans[0].conflicted is True
        result = UpgradeEvaluator(BundledCatalogue()).evaluate(normalized)
        for name in ('existing_wlan', 'six_ghz', 'mlo'):
            assert feature(result, name).status == 'Unconfirmed'
            assert all(item.status == 'Unknown' for item in feature(result, name).requirements)
        results.append(result.model_dump(mode='json'))
    assert results[0] == results[1]


def test_identical_duplicate_controller_wlans_are_deduplicated_without_losing_blockers():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence()
    normalized = from_audit_evidence(
        evidence.model_copy(update={'wlans': (evidence.wlans[0], evidence.wlans[0])})
    )
    assert len(normalized.wlans) == 1
    assert normalized.wlans[0].conflicted is False
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(normalized)
    assert requirement(result, 'replacement_ap_membership').status == 'NotMet'


def test_integration_port_and_path_proofs_survive_report_finalization():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.assembly import build_report
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.evidence import EvidenceRef, FrozenJSON, Subject
    from unifi_mapper.diagnostics.ap_room.render import finalize_report
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    evidence = controller_evidence(
        extra_switch={
            'uplink': {'uplink_mac': '02:00:00:00:00:20', 'uplink_remote_port': 1},
        }
    )
    records = evidence.records.to_dict()
    switch_source = 'integration_device:02:00:00:00:00:10'
    gateway_source = 'integration_device:02:00:00:00:00:20'
    records[switch_source]['interfaces']['ports'][0]['supplyFamily'] = 'TEST-SUPPLY'
    records[gateway_source] = {'interfaces': {'ports': [{'idx': 1, 'maxSpeedMbps': 2500}]}}
    field_refs = tuple(
        EvidenceRef(
            id=identity,
            source_id=source,
            subject=Subject(kind='integration', site='test-site'),
            field_path=path,
        )
        for identity, source, path in (
            ('switch-capability', switch_source, 'interfaces.ports[0].maxSpeedMbps'),
            ('switch-supply', switch_source, 'interfaces.ports[0].supplyFamily'),
            ('wrong-port-capability', switch_source, 'interfaces.ports[1].maxSpeedMbps'),
            (f'{gateway_source}:object', gateway_source, ''),
        )
    )
    evidence = evidence.model_copy(
        update={
            'records': FrozenJSON(records),
            'evidence': (*evidence.evidence, *field_refs),
            'request': evidence.request.model_copy(update={'compare_model': 'TEST-AP'}),
        }
    )
    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'ethernet_max_mbps': 2500,
                    'accepted_supply_families': ['TEST-SUPPLY'],
                }
            ],
        }
    )
    report = finalize_report(build_report(evidence, catalogue, AuditPolicy()), AuditPolicy())
    local = requirement(report.comparison, 'multigig_port_capable')
    supply = requirement(report.comparison, 'power_supply_family')
    path = requirement(report.comparison, 'multigig_path_capability')
    assert local.status == supply.status == path.status == 'Met'
    assert f'{switch_source}:object' in local.evidence_refs
    assert 'switch-capability' in local.evidence_refs
    assert 'switch-supply' in supply.evidence_refs
    assert {f'{switch_source}:object', f'{gateway_source}:object'} <= set(path.evidence_refs)
    retained = {reference.id: reference for reference in report.evidence}
    assert 'switch-capability' in retained
    assert 'switch-supply' in retained
    assert f'{gateway_source}:object' in retained
    assert 'wrong-port-capability' not in retained


def test_integration_capability_without_its_own_proof_is_unconfirmed():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence()
    evidence = evidence.model_copy(
        update={
            'evidence': tuple(
                reference
                for reference in evidence.evidence
                if not reference.source_id.startswith('integration_device:')
            ),
        }
    )
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(from_audit_evidence(evidence))
    assert requirement(result, 'multigig_port_capable').status == 'Unknown'


def test_large_inventory_keeps_only_contributing_wlan_proofs_within_report_budget():
    from unifi_mapper.diagnostics.ap_room.assembly import build_report
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.evidence import (
        ClientObservation,
        EvidenceRef,
        FrozenJSON,
        Subject,
    )
    from unifi_mapper.diagnostics.ap_room.render import finalize_report
    from unifi_mapper.diagnostics.ap_room.request import AuditPolicy

    profile_ids = [f'{number:024x}' for number in range(20)]
    network_ids = [f'{number:024x}' for number in range(100, 116)]
    wlan_ids = [f'{number:024x}' for number in range(200, 203)]
    group_ids = [f'{number:024x}' for number in range(300, 302)]
    evidence = controller_evidence(
        extra_switch={
            'uplink': {'uplink_mac': '02:00:00:00:00:20', 'port_idx': 16},
            'port_table': [
                {'port_idx': 8, 'portconf_id': profile_ids[0]},
                {'port_idx': 16, 'portconf_id': profile_ids[1]},
            ],
        }
    )
    rows = {
        'profiles': tuple(
            FrozenJSON({'_id': identity, 'forward': 'all'}) for identity in profile_ids
        ),
        'networks': tuple(
            FrozenJSON({'_id': identity, 'vlan': 20 + index})
            for index, identity in enumerate(network_ids)
        ),
        'wlans': tuple(
            FrozenJSON(
                {
                    '_id': identity,
                    'enabled': True,
                    'wlan_bands': ['5g', '6g'],
                    'ap_group_ids': [group_ids[0]],
                    'networkconf_id': network_ids[index],
                    'mlo_enabled': True,
                }
            )
            for index, identity in enumerate(wlan_ids)
        ),
        'ap_groups': tuple(
            FrozenJSON(
                {
                    '_id': identity,
                    'device_macs': [evidence.target.mac],
                }
            )
            for identity in group_ids
        ),
    }
    refs = [
        EvidenceRef(
            id=f'{source}:{row["_id"]}',
            source_id=source,
            subject=Subject(kind=source, site=evidence.target.site),
        )
        for source, records in rows.items()
        for row in records
    ]
    clients = tuple(
        ClientObservation(
            site=evidence.target.site,
            mac=f'02:00:00:00:01:{index:02x}',
            wired=False,
            active=True,
            ap_mac=evidence.target.mac,
            band='5g',
            protocol='be',
            mlo=True if index == 0 else None,
            observed_at=evidence.snapshots[0].received_at,
            evidence_refs=(f'clients:02:00:00:00:01:{index:02x}',),
        )
        for index in range(7)
    )
    refs.extend(
        EvidenceRef(
            id=client.evidence_refs[0],
            source_id='clients',
            subject=Subject(kind='client', owner_mac=client.mac, site=client.site),
        )
        for client in clients
    )
    evidence = evidence.model_copy(
        update={
            **rows,
            'clients': clients,
            'evidence': (*evidence.evidence, *refs),
        }
    )
    policy = AuditPolicy()
    report = finalize_report(build_report(evidence, BundledCatalogue(), policy), policy)
    assert report.truncation.encoded_bytes <= 512 * 1024
    retained = {reference.id for reference in report.evidence}
    assert {f'profiles:{identity}' for identity in profile_ids[:2]} <= retained
    assert {f'networks:{identity}' for identity in network_ids[:3]} <= retained
    assert {f'wlans:{identity}' for identity in wlan_ids} <= retained
    assert f'ap_groups:{group_ids[0]}' in retained
    assert retained.isdisjoint({f'profiles:{identity}' for identity in profile_ids[2:]})
    assert retained.isdisjoint({f'networks:{identity}' for identity in network_ids[3:]})
    assert f'ap_groups:{group_ids[1]}' not in retained
    for index, identity in enumerate(wlan_ids):
        requirements = [
            item
            for item in report.comparison.requirements
            if item.subject.kind == 'wlan' and item.subject.id == identity
        ]
        enabled = next(item for item in requirements if item.key == 'wlan_enabled')
        assert enabled.evidence_refs == (f'wlans:{identity}',)
        vlan = next(item for item in requirements if item.key == 'wlan_vlan_path')
        assert vlan.status == 'Met'
        assert f'networks:{network_ids[index]}' in vlan.evidence_refs
        assert {f'profiles:{profile_ids[0]}', f'profiles:{profile_ids[1]}'} <= set(
            vlan.evidence_refs
        )
        mlo = next(item for item in requirements if item.key == 'mlo_client_capability')
        assert mlo.status == 'Met'
        assert 'clients:02:00:00:00:01:00' in mlo.evidence_refs
        assert all(
            not ref.startswith('clients:') or ref == 'clients:02:00:00:00:01:00'
            for ref in mlo.evidence_refs
        )


def test_identical_duplicate_port_rows_are_counted_once_in_power_projection():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    row = {'port_idx': 8, 'poe_enable': True, 'poe_power': 10, 'poe_power_boundary': 'PSE'}
    evidence = controller_evidence(
        extra_switch={
            'total_max_power': 25,
            'total_max_power_boundary': 'PSE',
            'port_table': [row, dict(row)],
        }
    )
    evidence = evidence.model_copy(
        update={
            'request': evidence.request.model_copy(update={'compare_model': 'TEST-AP'}),
        }
    )
    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'reserved_power': {'watts': 20, 'boundary': 'PSE'},
                }
            ],
        }
    )
    normalized = from_audit_evidence(evidence)
    assert normalized.power.observed_total.watts == 10
    assert normalized.power.observed_total.complete is True
    result = UpgradeEvaluator(catalogue).evaluate(normalized)
    assert requirement(result, 'power_budget_projection').status == 'Met'
    assert result.facts['projected_total_w'] == 20
    assert result.facts['projected_remaining_w'] == 5


def test_conflicting_duplicate_other_port_makes_total_incomplete_in_both_orders():
    from tests.diagnostics.ap_room.upgrade_helpers import requirement
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    target = {'port_idx': 8, 'poe_enable': True, 'poe_power': 10, 'poe_power_boundary': 'PSE'}
    other = {'port_idx': 9, 'poe_enable': True, 'poe_power': 10, 'poe_power_boundary': 'PSE'}
    conflict = {**other, 'poe_power': 11}
    catalogue = InMemoryCatalogue(
        {
            'version': 1,
            'entries': [
                {
                    'model': 'TEST-AP',
                    'reserved_power': {'watts': 20, 'boundary': 'PSE'},
                }
            ],
        }
    )
    for extras in ((other, conflict), (conflict, other)):
        evidence = controller_evidence(
            extra_switch={
                'total_max_power': 25,
                'total_max_power_boundary': 'PSE',
                'port_table': [target, *extras],
            }
        )
        evidence = evidence.model_copy(
            update={
                'request': evidence.request.model_copy(update={'compare_model': 'TEST-AP'}),
            }
        )
        normalized = from_audit_evidence(evidence)
        assert normalized.power.observed_total is None or (
            normalized.power.observed_total.complete is False
        )
        result = UpgradeEvaluator(catalogue).evaluate(normalized)
        assert requirement(result, 'power_budget_projection').status == 'Unknown'
        assert result.facts['observed_total_power_w'] is None
        assert result.facts['projected_total_w'] is None


@pytest.mark.parametrize(
    'case_id',
    [
        'upgrade-01-exact-address-demonstrated-visitor',
        'upgrade-02-shared-hostname-is-not-identity',
        'upgrade-03-channel-alone-does-not-prove-band',
    ],
)
def test_exact_client_evidence_composes_into_the_comparison(case_id):
    from tests.diagnostics.ap_room.client_scenarios import analyze_client_case
    from tests.diagnostics.ap_room.upgrade_helpers import build_input, case_input
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    value, _ = case_input(case_id)
    evidence = build_input(value, UpgradeInput).model_copy(
        update={'clients': analyze_client_case(case_id)}
    )
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(evidence)
    assert_case_expected(case_id, result)


def test_controller_all_ap_mode_does_not_require_selected_group_enrollment():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, from_audit_evidence

    evidence = controller_evidence()
    wlan = evidence.wlans[0].to_dict()
    wlan['ap_group_mode'] = 'all'
    evidence = evidence.model_copy(update={'wlans': (FrozenJSON(wlan),)})
    result = UpgradeEvaluator(BundledCatalogue()).evaluate(
        from_audit_evidence(evidence), evidence.request
    )
    membership = [r for r in result.requirements if r.key == 'replacement_ap_membership']
    assert membership
    assert all(r.status == 'Met' for r in membership)
    assert not any(
        r.required_action == 'INCLUDE_REPLACEMENT_AP_IN_SELECTED_GROUP' for r in membership
    )
