"""Offline catalogue lookup and provenance behavior."""

import json
import pytest
from datetime import date
from pathlib import Path


def test_exact_catalogue_models_preserve_vendor_facts_without_power_inference():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue

    catalogue = BundledCatalogue()
    old = catalogue.lookup('U6-Pro')
    new = catalogue.lookup('U7-Pro')
    absent = catalogue.lookup('U7-Pro-Imaginary')
    assert old.entry.ethernet_max_mbps == 1000
    assert new.entry.ethernet_max_mbps == 2500
    assert new.entry.maximum_device_consumption_w == 21
    assert new.entry.power_method_label == 'PoE+'
    assert new.entry.accepted_supply_families is None
    assert new.entry.reserved_power is None
    assert absent.status == 'Unknown'
    assert absent.entry is None
    assert catalogue.lookup('u7-pro').entry is None
    assert catalogue.lookup('UAP6MP').entry.model == 'U6-Pro'


def test_bundled_claims_match_the_recorded_primary_source_evidence():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue

    evidence = json.loads(
        (Path(__file__).parent / 'fixtures' / 'catalogue-evidence.json').read_text()
    )
    for model, recorded in evidence['models'].items():
        entry = BundledCatalogue().lookup(model).entry
        assert entry is not None
        for field, expected in recorded['facts'].items():
            actual = getattr(entry, field)
            if field == 'bands_ghz':
                actual = list(actual)
            if field == 'spatial_streams_by_band':
                actual = {str(item.band_ghz).removesuffix('.0'): item.streams for item in actual}
            assert actual == expected, field
            source = next(claim for claim in entry.provenance if claim.field == field)
            assert source.source_url == recorded['source_url']
            assert source.verified_date == date(2026, 10, 29)
            assert source.retrieved_text_sha256 == recorded['retrieved_text_sha256']


def test_missing_package_resource_leaves_lookup_unknown():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue

    match = BundledCatalogue(resource_name='absent.yaml').lookup('U7-Pro')
    assert match.status == 'Unknown'
    assert match.reason == 'CATALOGUE_UNAVAILABLE'
    assert match.entry is None


def test_stale_provenance_remains_visible_without_inventing_new_facts():
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue

    match = BundledCatalogue(as_of=date(2028, 10, 29)).lookup('U7-Pro')
    assert match.provenance_stale is True
    assert match.oldest_verified_date == date(2026, 10, 29)
    assert match.entry.ethernet_max_mbps == 2500


@pytest.mark.parametrize(
    'entries',
    [
        [{'model': 'A', 'aliases': ['B']}, {'model': 'B'}],
        [{'model': 'A', 'aliases': ['A']}],
        [{'model': ''}],
        [{'model': 'A', 'ethernet_max_mbps': -1}],
        [{'model': 'A', 'maximum_device_consumption_w': float('nan')}],
        [{'model': 'A', 'unknown_marketing_fact': 'unverified'}],
    ],
)
def test_invalid_catalogues_are_rejected_before_lookup(entries):
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue

    with pytest.raises(ValueError):
        InMemoryCatalogue({'version': 1, 'entries': entries})


def test_absent_fact_and_source_do_not_gain_defaults():
    from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue

    catalogue = InMemoryCatalogue({'version': 1, 'entries': [{'model': 'MINIMAL'}]})
    match = catalogue.lookup('MINIMAL')
    assert match.entry.bands_ghz is None
    assert match.entry.ethernet_max_mbps is None
    assert match.oldest_verified_date is None
    assert match.provenance_stale is None


@pytest.mark.parametrize('bad', [True, False, float('inf'), -1])
def test_power_reservation_cannot_accept_boolean_or_invalid_watts(bad):
    from unifi_mapper.diagnostics.ap_room.catalogue import PowerAmount

    with pytest.raises(ValueError):
        PowerAmount(watts=bad, boundary='PSE')
