"""WLAN requirements must not couple ordinary 6 GHz service to MLO."""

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
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        'upgrade-12-new-replacement-missing-from-selected-ap-group',
    ],
)
def test_independent_wlan_feature_cases(case_id):
    assert_case_expected(case_id, evaluate_case(case_id))


def test_unknown_region_keeps_six_ghz_unconfirmed():
    result = evaluate_case(
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        lambda value: value['controller'].pop('region'),
    )
    assert requirement(result, 'six_ghz_region').status == 'Unknown'
    assert feature(result, 'six_ghz').status == 'Unconfirmed'
    assert feature(result, 'adoption').status == 'Ready'


@pytest.mark.parametrize(
    ('change', 'key', 'status'),
    [
        ({'bands_ghz': [60]}, 'existing_wlan_bands', 'NotMet'),
        ({'security_mode': 'UNSUPPORTED'}, 'six_ghz_security', 'NotMet'),
        ({'pmf': False}, 'six_ghz_pmf', 'NotMet'),
        ({'security_mode': None}, 'six_ghz_security', 'Unknown'),
        (
            {'ap_selection': {'mode': 'selected_groups', 'group_ids': ['missing']}},
            'replacement_ap_membership',
            'Unknown',
        ),
        ({'vlan_path': {'complete': False, 'carried_vlans': [20]}}, 'wlan_vlan_path', 'Unknown'),
        ({'vlan_path': {'complete': True, 'carried_vlans': [30]}}, 'wlan_vlan_path', 'NotMet'),
    ],
)
def test_explicit_wlan_failure_and_missing_evidence_are_distinct(change, key, status):
    result = evaluate_case(
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        lambda value: value['wlan'].update(change),
    )
    assert requirement(result, key).status == status


def test_new_device_requires_group_action_without_a_future_mac():
    def mutate(value):
        value['request'].pop('replacement_ap_mac')

    result = evaluate_case('upgrade-12-new-replacement-missing-from-selected-ap-group', mutate)
    atom = requirement(result, 'replacement_ap_membership')
    assert atom.status == 'NotMet'
    assert atom.required_action == 'INCLUDE_REPLACEMENT_AP_IN_SELECTED_GROUP'


def test_known_vendor_bands_without_prerequisite_rules_are_not_ready():
    def mutate(value):
        value['catalogue_ref'] = 'vendor-2026-10-29'
        value['request']['candidate_model'] = 'U7-Pro'

    result = evaluate_case('upgrade-11-disabled-mlo-does-not-block-six-ghz', mutate)
    assert feature(result, 'six_ghz').status == 'Unconfirmed'
    assert requirement(result, 'six_ghz_security').status == 'Unknown'
    assert requirement(result, 'six_ghz_firmware').status == 'Unknown'


def test_disabled_ssid_is_explicitly_outside_existing_service_continuity():
    result = evaluate_case(
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        lambda value: value['wlan'].update(enabled=False),
    )
    assert feature(result, 'existing_wlan').status == 'NotApplicable'
    assert all(
        atom.applicability == 'NotApplicable'
        for atom in feature(result, 'existing_wlan').requirements
    )


def test_conflicting_wlan_evidence_does_not_prove_compatibility():
    result = evaluate_case(
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        lambda value: value['wlan'].update(conflicted=True),
    )
    assert feature(result, 'existing_wlan').status == 'Unconfirmed'
    assert feature(result, 'six_ghz').status == 'Unconfirmed'


def test_explicit_mlo_client_evidence_can_satisfy_the_separate_capability_requirement():
    from unifi_mapper.diagnostics.ap_room.evidence import Subject
    from unifi_mapper.diagnostics.ap_room.report import ClientAssessment, Requirement

    client = ClientAssessment(
        requirements=(
            Requirement(
                feature='client_evidence',
                key='client.02:00:00:00:00:aa.mlo_demonstrated',
                subject=Subject(kind='client', owner_mac='02:00:00:00:00:aa'),
                status='Met',
                reason='EXPLICIT_MLO_STATE',
            ),
        )
    )
    result = evaluate_case(
        'upgrade-11-disabled-mlo-does-not-block-six-ghz',
        lambda value: value['wlan'].update(mlo_enabled=True),
        client_assessment=client,
    )
    assert requirement(result, 'mlo_client_capability').status == 'Met'
    assert feature(result, 'mlo').status == 'Ready'


def test_direct_wlan_evaluation_does_not_select_one_of_conflicting_duplicate_ids():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.wlan import WlanInput, evaluate_wlans

    candidate = BundledCatalogue().lookup('U7-Pro').entry
    enabled = WlanInput(id='duplicate', enabled=True, bands_ghz=(60,))
    disabled = WlanInput(id='duplicate', enabled=False)
    results = []
    for rows in ((enabled, disabled), (disabled, enabled)):
        result = evaluate_wlans(candidate, rows, 'site', None, False, None, None, None)
        assert result.facts['wlan_count'] == 1
        assert all(item.status == 'Unknown' for item in result.requirements)
        assert all(item.applicability == 'Applicable' for item in result.requirements)
        results.append(result.model_dump(mode='json'))
    assert results[0] == results[1]


def test_disabled_anonymous_wlan_cannot_rewrite_another_anonymous_wlans_blocker():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.wlan import WlanInput, evaluate_wlans

    candidate = BundledCatalogue().lookup('U7-Pro').entry
    enabled = WlanInput(enabled=True, bands_ghz=(60,))
    disabled = WlanInput(enabled=False)
    for rows in ((enabled, disabled), (disabled, enabled)):
        result = evaluate_wlans(candidate, rows, 'site', None, False, None, None, None)
        assert any(
            item.key == 'existing_wlan_bands' and item.status == 'NotMet'
            for item in result.requirements
        )
