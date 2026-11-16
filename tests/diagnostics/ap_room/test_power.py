"""Measured replacement projections require matching boundaries and identity."""

import pytest
from tests.diagnostics.ap_room.upgrade_helpers import (
    assert_case_expected,
    evaluate_case,
    feature,
    requirement,
)


@pytest.mark.parametrize(
    'case_id',
    [
        'upgrade-08-ample-budget-does-not-prove-port-supply',
        'upgrade-09-reclaim-only-confirmed-old-measured-draw',
        'upgrade-10-pse-budget-and-pd-demand-are-not-directly-comparable',
    ],
)
def test_power_cases(case_id):
    assert_case_expected(case_id, evaluate_case(case_id))


@pytest.mark.parametrize(
    ('change', 'key', 'status'),
    [
        ({'old_ap_draw': None}, 'replacement_draw_reclaim', 'Unknown'),
        ({'replacement_relationship_confirmed': False}, 'replacement_draw_reclaim', 'Unknown'),
        ({'observation_time': '2026-10-28T12:00:00Z'}, 'power_budget_projection', 'Unknown'),
        (
            {'observed_total': {'watts': 5, 'boundary': 'PSE', 'complete': True}},
            'power_budget_projection',
            'Unknown',
        ),
        ({'budget': {'watts': 90, 'boundary': 'PSE'}}, 'power_budget_projection', 'NotMet'),
        ({'budget': {'watts': 91, 'boundary': 'PSE'}}, 'power_budget_projection', 'Met'),
    ],
)
def test_incomplete_inconsistent_or_exhausted_power_data(change, key, status):
    result = evaluate_case(
        'upgrade-09-reclaim-only-confirmed-old-measured-draw',
        lambda value: value['power'].update(change),
    )
    assert requirement(result, key).status == status


def test_disabled_power_blocks_adoption_even_with_ample_budget():
    result = evaluate_case(
        'upgrade-09-reclaim-only-confirmed-old-measured-draw',
        lambda value: value['attachment'].update(poe_enabled=False),
    )
    assert requirement(result, 'power_enabled').status == 'NotMet'
    assert feature(result, 'adoption').status == 'NotReady'


def test_draw_on_other_port_is_never_reclaimed():
    result = evaluate_case(
        'upgrade-09-reclaim-only-confirmed-old-measured-draw',
        lambda value: value['power']['old_ap_draw'].update(port=9),
    )
    assert result.facts['reclaimed_w'] is None
    assert result.facts['projected_total_w'] is None


def test_finite_inputs_that_overflow_projection_become_unknown():
    def change(value):
        value['power']['observed_total']['watts'] = 1e308
        value['power']['old_ap_draw']['watts'] = 0
        value['candidate_power_evidence'] = {
            'watts': 1e308,
            'boundary': 'PSE',
            'replaces_catalogue_reservation': True,
        }

    result = evaluate_case('upgrade-09-reclaim-only-confirmed-old-measured-draw', change)
    assert requirement(result, 'power_budget_projection').status == 'Unknown'
    assert result.facts['projected_total_w'] is None


def test_conflicting_port_occupant_invalidates_even_a_confirmed_replacement_input():
    def change(value):
        value['attachment']['port_table']['connected_device_mac'] = '02:00:00:00:00:bb'

    result = evaluate_case('upgrade-09-reclaim-only-confirmed-old-measured-draw', change)
    for key in ('replacement_draw_reclaim', 'power_budget_projection'):
        result_atom = requirement(result, key)
        assert result_atom.status == 'Unknown'
        assert result_atom.reason == 'ATTACHMENT_IDENTITY_CONFLICT'
    assert result.facts['reclaimed_w'] is None
    assert result.facts['projected_total_w'] is None


def test_equivalent_normalized_port_occupant_preserves_exact_reclaim():
    def change(value):
        value['attachment']['port_table']['connected_device_mac'] = '02-00-00-00-00-01'

    result = evaluate_case('upgrade-09-reclaim-only-confirmed-old-measured-draw', change)
    assert requirement(result, 'replacement_draw_reclaim').status == 'Met'
    assert result.facts['reclaimed_w'] == 10
