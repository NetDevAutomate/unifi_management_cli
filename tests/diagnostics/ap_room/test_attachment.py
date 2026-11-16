"""Port configuration is independent from basic power/adoption readiness."""

from tests.diagnostics.ap_room.upgrade_helpers import (
    assert_case_expected,
    evaluate_case,
    feature,
    requirement,
)


def test_explicit_override_beats_forced_profile_without_proving_physical_link():
    result = evaluate_case('upgrade-06-explicit-override-beats-forced-profile')
    assert requirement(result, 'multigig_configuration').status == 'Met'
    assert requirement(result, 'multigig_configuration').reason == 'OVERRIDE_AUTONEG_ENABLED'
    assert requirement(result, 'multigig_physical_link').status == 'Unknown'
    assert result.facts['effective_autoneg'] is True
    assert result.facts['effective_autoneg_source'] == 'override'
    assert result.facts['effective_forced_speed_mbps'] is None


def test_forced_gigabit_profile_blocks_only_multigig():
    result = evaluate_case('upgrade-07-forced-gigabit-blocks-multigig-only')
    assert feature(result, 'adoption').status == 'Ready'
    assert feature(result, 'multigig').status == 'NotReady'
    assert requirement(result, 'multigig_physical_link').status == 'Unknown'
    assert requirement(result, 'multigig_configuration').required_action == (
        'REVIEW_ATTACHMENT_PORT_RATE_CONFIGURATION'
    )
    assert result.facts['effective_forced_speed_mbps'] == 1000
    assert result.facts['effective_autoneg_source'] == 'profile'


def test_mesh_cycle_does_not_turn_former_children_into_current_dependants():
    case_id = 'upgrade-13-current-former-mesh-and-cycle-remain-distinct'
    assert_case_expected(case_id, evaluate_case(case_id))


def test_mesh_hop_limit_is_an_explicit_gap():
    def change(value):
        value['mesh']['hop_limit'] = 1
        value['mesh']['current_edges'] = [
            {'child_mac': '02:00:00:00:00:31', 'parent_mac': '02:00:00:00:00:01'},
            {'child_mac': '02:00:00:00:00:32', 'parent_mac': '02:00:00:00:00:31'},
        ]

    result = evaluate_case('upgrade-13-current-former-mesh-and-cycle-remain-distinct', change)
    assert requirement(result, 'mesh_descendants_complete').reason == 'TOPOLOGY_HOP_LIMIT'
    assert result.facts['traversal_complete'] is False


def test_missing_mesh_inventory_is_unknown_not_no_dependants():
    def change(value):
        value.pop('mesh')

    result = evaluate_case('upgrade-13-current-former-mesh-and-cycle-remain-distinct', change)
    assert feature(result, 'mesh').status == 'Unconfirmed'
    assert requirement(result, 'mesh_descendants_complete').status == 'Unknown'


def test_stale_port_evidence_cannot_prove_multigig_configuration():
    result = evaluate_case(
        'upgrade-06-explicit-override-beats-forced-profile',
        lambda value: value['attachment'].update(observed_at='2026-10-28T00:00:00Z'),
    )
    assert requirement(result, 'multigig_configuration').status == 'Unknown'
    assert requirement(result, 'multigig_port_capable').status == 'Unknown'


def test_destination_path_uses_common_ancestor_and_never_predicts_throughput():
    from unifi_mapper.diagnostics.ap_room.attachment import TopologyEdge, TopologyGraph

    graph = TopologyGraph(
        (
            TopologyEdge(
                child_mac='02:00:00:00:00:01',
                parent_mac='02:00:00:00:00:10',
                medium='wired',
                max_mbps=2500,
            ),
            TopologyEdge(
                child_mac='02:00:00:00:00:02',
                parent_mac='02:00:00:00:00:10',
                medium='wired',
                max_mbps=1000,
            ),
            TopologyEdge(
                child_mac='02:00:00:00:00:10',
                parent_mac='02:00:00:00:00:20',
                medium='wired',
                max_mbps=10000,
            ),
        )
    )
    path, gap = graph.path_between('02:00:00:00:00:01', '02:00:00:00:00:02')
    assert gap is None
    assert path == ('02:00:00:00:00:01', '02:00:00:00:00:10', '02:00:00:00:00:02')


def test_unknown_destination_does_not_manufacture_a_path():
    from unifi_mapper.diagnostics.ap_room.attachment import TopologyGraph

    path, gap = TopologyGraph(()).path_between('02:00:00:00:00:01', '02:00:00:00:00:02')
    assert path == ()
    assert gap == 'DESTINATION_PATH_UNVERIFIED'


def test_exact_observed_replacement_link_can_confirm_multigig():
    def change(value):
        value['attachment']['physical_link_proof'] = {
            'replacement_mac': '02:00:00:00:00:02',
            'switch_mac': '02:00:00:00:00:10',
            'port': 8,
            'negotiated_mbps': 2500,
            'observed_at': '2026-10-29T11:59:50Z',
            'quality': 'observed',
        }

    result = evaluate_case('upgrade-06-explicit-override-beats-forced-profile', change)
    assert requirement(result, 'multigig_physical_link').status == 'Met'


def test_other_replacement_or_stale_link_proof_remains_unknown():
    def change(value):
        value['attachment']['physical_link_proof'] = {
            'replacement_mac': '02:00:00:00:00:aa',
            'switch_mac': '02:00:00:00:00:10',
            'port': 8,
            'negotiated_mbps': 2500,
            'observed_at': '2026-10-28T11:59:50Z',
            'quality': 'observed',
        }

    result = evaluate_case('upgrade-06-explicit-override-beats-forced-profile', change)
    assert requirement(result, 'multigig_physical_link').status == 'Unknown'
