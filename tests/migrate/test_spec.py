"""MigrationSpec: defaults, and every validation rule that protects the order of the cutover."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tests.contract.controller_stub import load_fixtures
from tests.migrate.conftest import PARKING, SRC, TEMP
from unifi_mapper.migrate.spec import (
    MigrationSpec,
    SpecError,
    default_parking_subnet,
    default_temp_subnet,
    find_source,
    rebase,
    resolve_spec,
)


def networks() -> list[dict]:
    return load_fixtures()['networkconf']


def test_the_defaults_resolve_against_the_recorded_site() -> None:
    resolved = resolve_spec(MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING), networks())
    assert resolved.source_id == SRC
    assert resolved.source_name == 'Home LAN'
    assert (resolved.target_name, resolved.target_vid) == ('Home', 125)
    assert resolved.final_subnet == '192.0.2.1/26'
    assert resolved.stub_name == 'Default-stub'


def test_default_subnets_follow_the_vid_and_the_source() -> None:
    assert default_temp_subnet(125) == '10.125.0.254/24'
    assert default_temp_subnet(300) is None
    assert default_parking_subnet('203.0.113.1/26') == '203.0.254.1/26'
    assert default_parking_subnet('203.0.254.1/26') is None


def test_the_default_spec_needs_no_options_on_a_site_without_clashes() -> None:
    resolved = resolve_spec(MigrationSpec(), networks())
    assert resolved.temp_subnet == '10.125.0.254/24'
    assert resolved.parking_subnet == '192.0.254.1/26'


def test_the_spec_is_frozen() -> None:
    spec = MigrationSpec()
    with pytest.raises(ValidationError):
        spec.target_vid = 10  # type: ignore[misc]


@pytest.mark.parametrize('vid', [0, 1, 4095])
def test_vid_outside_2_to_4094_is_refused(vid: int) -> None:
    with pytest.raises(ValidationError):
        MigrationSpec(target_vid=vid)


def _problems(**kwargs: object) -> list[str]:
    with pytest.raises(SpecError) as raised:
        resolve_spec(
            MigrationSpec.model_validate(
                {'temp_subnet': TEMP, 'parking_subnet': PARKING, **kwargs}
            ),
            networks(),
        )
    return raised.value.problems


def test_a_vid_in_use_is_refused() -> None:
    assert any('VLAN 20 is used by IoT' in p for p in _problems(target_vid=20))


def test_a_target_name_in_use_is_refused() -> None:
    assert any("'iot' is already a network" in p.lower() for p in _problems(target_name='IoT'))


def test_a_stub_name_in_use_is_refused() -> None:
    assert any('stub name' in p for p in _problems(stub_name='CCTV'))


def test_overlapping_temp_and_parking_subnets_are_refused() -> None:
    problems = _problems(temp_subnet='203.0.113.5/26', parking_subnet='198.51.100.70/26')
    assert any('temp subnet 203.0.113.5/26 overlaps CCTV' in p for p in problems)
    assert any('parking subnet 198.51.100.70/26 overlaps OpenVPN Server' in p for p in problems)


def test_temp_and_parking_must_not_overlap_each_other() -> None:
    problems = _problems(parking_subnet=TEMP)
    assert any('temp and parking subnets overlap' in p for p in problems)


def test_an_unparseable_subnet_is_refused() -> None:
    assert any('not an address/prefix' in p for p in _problems(temp_subnet='nonsense'))


def test_final_subnet_must_equal_the_sources() -> None:
    problems = _problems(final_subnet='192.0.2.2/26')
    assert any('final subnet 192.0.2.2/26 is not the source' in p for p in problems)


def test_a_source_given_by_id_must_exist() -> None:
    assert any('no network with id' in p for p in _problems(source_id='nope'))


def test_find_source_needs_exactly_one_default() -> None:
    nets = networks()
    assert find_source(nets, None)['_id'] == SRC
    twice = nets + [{**nets[0], '_id': 'other'}]
    with pytest.raises(SpecError, match='2 networks'):
        find_source(twice, None)
    with pytest.raises(SpecError, match='no network'):
        find_source([n for n in nets if n['_id'] != SRC], None)


def test_a_source_without_a_subnet_is_refused() -> None:
    nets = [{**n, 'ip_subnet': None} if n['_id'] == SRC else n for n in networks()]
    with pytest.raises(SpecError) as raised:
        resolve_spec(MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING), nets)
    assert any('has no ip_subnet' in p for p in raised.value.problems)


def test_a_vid_above_255_needs_an_explicit_temp_subnet() -> None:
    assert any('--temp-subnet' in p for p in _problems(target_vid=300, temp_subnet=None))


def test_rebase_keeps_the_host_offset() -> None:
    assert rebase('192.0.2.10', '192.0.2.1/26', '198.51.100.193/26') == '198.51.100.202'
    with pytest.raises(ValueError, match='outside'):
        rebase('192.0.2.200', '192.0.2.1/24', '198.51.100.193/26')
