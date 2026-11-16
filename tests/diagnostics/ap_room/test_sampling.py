import json
import pytest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from sampling_scenarios import DATA_PATH, evaluate_sampling_case, metric, sampling_case, snapshot
from unifi_mapper.diagnostics.ap_room.evidence import ChangeObservation
from unifi_mapper.diagnostics.ap_room.sampling import SampleEvaluator


def test_S01_rates_use_each_owners_clock():
    result = evaluate_sampling_case('S01')
    assert metric(result, 'tx_packets_per_second').value == 6.0
    assert metric(result, 'retry_attempt_ratio_percent').value == 2.0
    assert metric(result, 'rx_bytes_per_second').value == 5000.0
    assert metric(result, 'rx_bytes_per_second').elapsed_seconds == 120
    assert result.snapshot_ids == ('baseline', 'followup')


def test_S02_large_decimal_counters_remain_exact():
    result = evaluate_sampling_case('S02')
    assert metric(result, 'delta_tx_packets').value == 101
    assert metric(result, 'tx_packets_per_second').value == 1.01
    assert metric(result, 'retry_attempt_ratio_percent').value == 0.0


def test_S03_missing_retries_preserve_packet_and_byte_rates():
    result = evaluate_sampling_case('S03')
    assert metric(result, 'tx_packets_per_second').value == 6
    assert metric(result, 'rx_bytes_per_second').value == 6000
    ratio = metric(result, 'retry_attempt_ratio_percent')
    assert ratio.value is None
    assert ratio.validity == 'Unknown'
    assert ratio.reason == 'required_counter_missing'
    assert result.status == 'Partial'


def test_S04_reboot_takes_precedence_and_preserves_switch_interval():
    result = evaluate_sampling_case('S04')
    packets = metric(result, 'tx_packets_per_second')
    assert packets.validity == 'Unknown'
    assert packets.reason == 'owner_reboot'
    assert packets.value is None
    assert packets.elapsed_seconds is None
    assert metric(result, 'rx_bytes_per_second').value == 6000


def test_S05_counter_regression_is_unavailable_not_a_wrap():
    result = evaluate_sampling_case('S05')
    packets = metric(result, 'tx_packets_per_second')
    assert packets.value is None
    assert packets.reason == 'counter_regression'
    assert packets.elapsed_seconds is None
    assert metric(result, 'retry_attempt_ratio_percent').value is None
    assert metric(result, 'rx_bytes_per_second').value == 6000


def test_S06_replaced_vap_never_borrows_another_bssid_baseline():
    result = evaluate_sampling_case('S06')
    old = metric(result, 'tx_packets_per_second', bssid='02:00:00:00:11:01')
    new = metric(result, 'tx_packets_per_second', bssid='02:00:00:00:11:02')
    stable = metric(result, 'tx_packets_per_second', bssid='02:00:00:00:16:01')
    assert (old.value, old.reason) == (None, 'vap_disappeared')
    assert (new.value, new.reason) == (None, 'vap_baseline_missing')
    assert stable.value == 5
    assert result.status == 'Partial'


def test_S07_changed_channel_or_width_invalidates_only_the_radio():
    result = evaluate_sampling_case('S07')
    packets = metric(result, 'tx_packets_per_second')
    assert packets.value is None
    assert packets.reason == 'radio_configuration_changed'
    assert metric(result, 'rx_bytes_per_second').value == 6000


def test_S08_second_http_response_does_not_prove_advancing_owner_time():
    result = evaluate_sampling_case('S08')
    packets = metric(result, 'tx_packets_per_second')
    assert packets.value is None
    assert packets.reason == 'owner_observation_not_advancing'
    assert metric(result, 'rx_bytes_per_second').value == 6000


def test_S09_quiet_interval_has_valid_zero_activity_but_no_ratio():
    result = evaluate_sampling_case('S09')
    assert metric(result, 'delta_tx_packets').value == 0
    assert metric(result, 'tx_packets_per_second').value == 0
    ratio = metric(result, 'retry_attempt_ratio_percent')
    assert (ratio.value, ratio.validity, ratio.reason) == (None, 'Unknown', 'no_traffic')
    assert result.status == 'Complete'


def test_S10_retry_attempts_are_not_clamped_to_packet_loss_probability():
    result = evaluate_sampling_case('S10')
    assert metric(result, 'retry_attempt_ratio_percent').value == 101.0


def edited_sampling(edit):
    data = sampling_case('S01')['input']
    edit(data)
    return SampleEvaluator().evaluate(
        snapshot(data['snapshots'][0]), snapshot(data['snapshots'][1]), data['selector']
    )


def test_positive_retries_without_packets_are_inconsistent():
    def edit(data):
        data['snapshots'][1]['devices'][0]['vap_table'][0]['tx_packets'] = 1000

    result = edited_sampling(edit)
    ratio = metric(result, 'retry_attempt_ratio_percent')
    assert (ratio.value, ratio.validity, ratio.reason) == (
        None,
        'Unknown',
        'inconsistent_counters',
    )
    assert metric(result, 'tx_packets_per_second').value == 0


@pytest.mark.parametrize('field', ['bssid', 'wlanconf_id', 'radio'])
def test_missing_vap_identity_never_matches_by_position_or_ssid(field):
    def edit(data):
        for snap in data['snapshots']:
            del snap['devices'][0]['vap_table'][0][field]

    result = edited_sampling(edit)
    rows = [
        row
        for row in result.metrics
        if row.name == 'tx_packets_per_second' and row.subject.kind == 'vap'
    ]
    assert rows
    assert all(row.value is None and row.reason == 'vap_identity_missing' for row in rows)


def test_duplicate_vap_identity_is_unknown_instead_of_last_row_winning():
    def edit(data):
        table = data['snapshots'][1]['devices'][0]['vap_table']
        table.append(deepcopy(table[0]))

    result = edited_sampling(edit)
    value = metric(result, 'tx_packets_per_second')
    assert (value.value, value.reason) == (None, 'duplicate_identity')


def test_changed_wlan_identity_is_not_a_continuous_vap():
    def edit(data):
        data['snapshots'][1]['devices'][0]['vap_table'][0]['wlanconf_id'] = 'new-wlan'

    result = edited_sampling(edit)
    assert all(value.value is None for value in result.metrics if value.subject.kind == 'vap')


def test_known_scoped_change_invalidates_unchanged_endpoint_fields():
    data = sampling_case('S06')['input']
    # Keep both bands stable so only the independently observed change invalidates one.
    data['snapshots'][1]['devices'][0]['vap_table'][1]['bssid'] = '02:00:00:00:11:01'
    result = SampleEvaluator().evaluate(
        *(snapshot(row) for row in data['snapshots']),
        data['selector'],
        changes=(
            ChangeObservation(
                site='default',
                owner_mac=data['selector'],
                observed_at=datetime.fromtimestamp(1793275250, timezone.utc),
                kind='radio_configuration_changed',
                radio='na',
                evidence_refs=('change:radio',),
            ),
        ),
    )
    changed = metric(result, 'tx_packets_per_second', bssid='02:00:00:00:11:01')
    assert (changed.value, changed.reason) == (None, 'radio_configuration_changed')
    assert 'change:radio' in changed.evidence_refs
    assert metric(result, 'tx_packets_per_second', bssid='02:00:00:00:16:01').value == 5


def test_retry_counter_gap_preserves_independent_vap_bytes():
    def edit(data):
        data['snapshots'][0]['devices'][0]['vap_table'][0]['rx_bytes'] = 1000
        follow = data['snapshots'][1]['devices'][0]['vap_table'][0]
        follow['rx_bytes'] = 21000
        follow['tx_retries'] = True

    result = edited_sampling(edit)
    assert metric(result, 'rx_bytes_per_second', bssid='02:00:00:00:11:01').value == 200
    ratio = metric(result, 'retry_attempt_ratio_percent')
    assert (ratio.value, ratio.reason) == (None, 'invalid_counter')


def test_aggregate_retry_ratio_weights_packet_counts_and_keeps_partial_coverage():
    def edit(data):
        for number, snap in enumerate(data['snapshots']):
            table = snap['devices'][0]['vap_table']
            second = deepcopy(table[0])
            second.update(
                bssid='02:00:00:00:11:02',
                wlanconf_id='second-wlan',
                tx_packets=2000 + 100 * number,
                tx_retries=100 + 50 * number,
            )
            table.append(second)
            third = deepcopy(table[0])
            third.update(bssid='02:00:00:00:11:03', wlanconf_id='third-wlan')
            if number:
                del third['tx_retries']
            table.append(third)

    result = edited_sampling(edit)
    aggregate = metric(result, 'aggregate_retry_attempt_ratio_percent')
    assert aggregate.value == pytest.approx(8.857142857142858)  # 62 / 700, not (2 + 50) / 2.
    assert aggregate.validity == 'Valid'
    assert result.partial_coverage is True


def test_missing_followup_never_uses_the_baseline_again():
    case = sampling_case('S12')['input']
    result = SampleEvaluator().evaluate(
        snapshot(case['snapshots'][0]), None, case['selector'], missing_reason='deadline'
    )
    assert result.status == 'Unknown'
    assert result.snapshot_ids == ('baseline',)
    assert result.metrics == ()
    assert result.reasons == ('deadline',)


def test_conflicting_duplicate_owner_invalidates_only_that_owner():
    def edit(data):
        table = data['snapshots'][1]['devices']
        duplicate = deepcopy(table[0])
        duplicate['vap_table'][0]['tx_packets'] = 9000
        table.append(duplicate)

    result = edited_sampling(edit)
    value = metric(result, 'tx_packets_per_second')
    assert (value.value, value.reason) == (None, 'duplicate_identity')
    assert metric(result, 'rx_bytes_per_second').value == 5000


def test_missing_followup_owner_keeps_baseline_identity_and_switch_metrics():
    def edit(data):
        data['snapshots'][1]['devices'].pop(0)

    result = edited_sampling(edit)
    value = metric(result, 'tx_packets_per_second')
    assert (value.value, value.reason) == (None, 'owner_observation_missing')
    assert metric(result, 'rx_bytes_per_second').value == 5000


@pytest.mark.parametrize('missing', ['ap', 'uplink', 'empty_uplink', 'null_uplink'])
def test_lost_attachment_without_current_port_occupant_is_unknown(missing):
    def edit(data):
        for sample in data['snapshots']:
            del sample['devices'][1]['port_table'][0]['connected_device_mac']
        followup = data['snapshots'][1]['devices']
        if missing == 'ap':
            followup.pop(0)
        elif missing == 'uplink':
            del followup[0]['uplink']
        else:
            followup[0]['uplink'] = {} if missing == 'empty_uplink' else None

    result = edited_sampling(edit)
    port = metric(result, 'rx_bytes_per_second')
    assert (port.value, port.validity, port.reason) == (
        None,
        'Unknown',
        'attachment_observation_missing',
    )
    if missing != 'ap':
        assert metric(result, 'tx_packets_per_second').value == 6


def test_current_ap_uplinks_prove_attachment_without_redundant_port_occupants():
    def edit(data):
        for sample in data['snapshots']:
            del sample['devices'][1]['port_table'][0]['connected_device_mac']

    result = edited_sampling(edit)
    port = metric(result, 'rx_bytes_per_second')
    assert (port.value, port.validity) == (5000, 'Valid')
    assert {'baseline:02:00:00:00:01:01', 'followup:02:00:00:00:01:01'} <= set(port.evidence_refs)


@pytest.mark.parametrize('sample_index', [0, 1])
def test_contradictory_port_occupant_overrides_matching_ap_uplink(sample_index):
    def edit(data):
        data['snapshots'][sample_index]['devices'][1]['port_table'][0]['connected_device_mac'] = (
            '02:00:00:00:01:02'
        )

    result = edited_sampling(edit)
    port = metric(result, 'rx_bytes_per_second')
    assert (port.value, port.reason) == (None, 'attachment_changed')
    assert metric(result, 'tx_packets_per_second').value == 6


def test_other_site_snapshot_cannot_supply_counters_for_same_mac():
    def edit(data):
        data['snapshots'][1]['site'] = 'other-site'

    result = edited_sampling(edit)
    assert result.status == 'Unknown'
    assert result.metrics == ()
    assert result.reasons == ('owner_identity_changed',)


def test_unrelated_record_with_no_mac_does_not_abort_selected_ap_sampling():
    def edit(data):
        data['snapshots'][1]['devices'].append({'name': 'incomplete discovery record'})

    result = edited_sampling(edit)
    assert metric(result, 'tx_packets_per_second').value == 6


def test_port_reassignment_cannot_supply_target_interval():
    def edit(data):
        data['snapshots'][1]['devices'][1]['port_table'][0]['connected_device_mac'] = (
            '02:00:00:00:01:02'
        )

    result = edited_sampling(edit)
    port = metric(result, 'rx_bytes_per_second')
    assert (port.value, port.reason) == (None, 'attachment_changed')
    assert metric(result, 'tx_packets_per_second').value == 6


def test_byte_measurements_report_byte_and_bit_units():
    result = evaluate_sampling_case('S01')
    assert metric(result, 'delta_rx_bytes').unit == 'bytes'
    assert metric(result, 'rx_bytes_per_second').unit == 'bytes/s'
    assert metric(result, 'rx_bits_per_second').unit == 'bit/s'


def test_change_after_owner_observation_but_before_http_receipt_invalidates_interval():
    data = sampling_case('S01')['input']
    result = SampleEvaluator().evaluate(
        *(snapshot(row) for row in data['snapshots']),
        data['selector'],
        changes=(
            ChangeObservation(
                site='default',
                owner_mac=data['selector'],
                observed_at=datetime.fromtimestamp(1793275201, timezone.utc),
                kind='radio_configuration_changed',
            ),
        ),
    )
    assert metric(result, 'tx_packets_per_second').reason == 'radio_configuration_changed'


def test_missing_radio_table_is_an_explicit_gap_even_when_port_sampling_succeeds():
    def edit(data):
        for snap in data['snapshots']:
            del snap['devices'][0]['vap_table']

    result = edited_sampling(edit)
    assert result.status == 'Partial'
    assert 'vap_observation_missing' in result.reasons
    assert metric(result, 'rx_bytes_per_second').value == 5000


def test_missing_radio_configuration_does_not_certify_continuity():
    def edit(data):
        for snap in data['snapshots']:
            ap = snap['devices'][0]
            ap['radio_table'] = []
            del ap['vap_table'][0]['channel_width_mhz']

    result = edited_sampling(edit)
    value = metric(result, 'tx_packets_per_second')
    assert (value.value, value.reason) == (None, 'radio_configuration_missing')


def test_oversized_numeric_counter_cannot_emit_an_infinite_rate():
    def edit(data):
        data['snapshots'][1]['devices'][0]['vap_table'][0]['tx_packets'] = 10**400

    result = edited_sampling(edit)
    value = metric(result, 'tx_packets_per_second')
    assert value.value is None
    assert value.validity == 'Unknown'
    assert metric(result, 'rx_bytes_per_second').value == 5000


def test_pathologically_long_counter_text_is_invalid_instead_of_an_exception():
    from unifi_mapper.diagnostics.ap_room.sampling import parse_counter

    assert parse_counter('9' * 10000) is None


def test_bits_rate_overflow_does_not_invalidate_finite_byte_rate():
    def edit(data):
        data['snapshots'][0]['devices'][1]['port_table'][0]['rx_bytes'] = 0
        data['snapshots'][1]['devices'][1]['port_table'][0]['rx_bytes'] = 10**310

    result = edited_sampling(edit)
    byte_rate = metric(result, 'rx_bytes_per_second')
    bit_rate = metric(result, 'rx_bits_per_second')
    assert byte_rate.value == pytest.approx(8.333333333333333e307)
    assert byte_rate.validity == 'Valid'
    assert bit_rate.value is None
    assert bit_rate.validity == 'Unknown'


@pytest.mark.parametrize('with_change', [False, True])
def test_uppercase_radio_names_match_configuration_and_scoped_changes(with_change):
    data = sampling_case('S01')['input']
    for sample in data['snapshots']:
        owner = sample['devices'][0]
        owner['radio_table'][0]['radio'] = 'NA'
        owner['vap_table'][0]['radio'] = 'NA'
        del owner['vap_table'][0]['channel_width_mhz']
    changes = (
        (
            ChangeObservation(
                site='default',
                owner_mac=data['selector'],
                radio='NA',
                observed_at=datetime.fromtimestamp(1793275250, timezone.utc),
                kind='DEVICE_CONFIG_CHANGED',
            ),
        )
        if with_change
        else ()
    )
    result = SampleEvaluator().evaluate(
        *(snapshot(row) for row in data['snapshots']),
        data['selector'],
        changes=changes,
    )
    value = metric(result, 'tx_packets_per_second')
    if with_change:
        assert (value.value, value.reason) == (None, 'radio_configuration_changed')
    else:
        assert (value.value, value.validity) == (6, 'Valid')


@pytest.mark.parametrize('kind', ['radio', 'port'])
@pytest.mark.parametrize('reverse', [False, True])
def test_many_changes_keep_one_latest_matching_witness(kind, reverse):
    data = sampling_case('S01')['input']
    start = datetime.fromtimestamp(1793275200, timezone.utc)
    owner = data['selector'] if kind == 'radio' else '02:00:00:00:02:01'
    changes = [
        ChangeObservation(
            site='default',
            owner_mac=owner,
            observed_at=start + timedelta(microseconds=(index + 1) * 40000),
            kind='DEVICE_CONFIG_CHANGED',
            source_id='changes',
            radio='na' if kind == 'radio' else None,
            port_index=5 if kind == 'port' else None,
            evidence_refs=(f'changes:{index}',),
        )
        for index in range(2000)
    ]
    changes[-1] = changes[-1].model_copy(
        update={
            'evidence_refs': tuple(f'other:{index}' for index in range(100)) + ('changes:1999',),
        }
    )
    changes.append(
        ChangeObservation(
            site='default',
            owner_mac=owner,
            observed_at=start + timedelta(seconds=99),
            kind='DEVICE_CONFIG_CHANGED',
            source_id='changes',
            radio='6e' if kind == 'radio' else None,
            port_index=6 if kind == 'port' else None,
            evidence_refs=('changes:irrelevant-later',),
        )
    )
    result = SampleEvaluator().evaluate(
        *(snapshot(row) for row in data['snapshots']),
        data['selector'],
        changes=tuple(reversed(changes) if reverse else changes),
    )
    affected = [
        row
        for row in result.metrics
        if row.subject.kind == ('vap' if kind == 'radio' else 'switch_port')
    ]
    for row in affected:
        assert row.validity == 'Unknown'
        assert row.evidence_refs == (
            f'baseline:{owner}',
            f'followup:{owner}',
            'changes:1999',
        )
    unaffected = metric(
        result, 'rx_bytes_per_second' if kind == 'radio' else 'tx_packets_per_second'
    )
    assert unaffected.validity == 'Valid'
    assert len(result.model_dump_json().encode()) < 20000


@pytest.mark.parametrize(
    'case',
    [case for case in json.loads(DATA_PATH.read_text())['cases'] if case['expected']['metrics']],
    ids=lambda case: case['id'],
)
def test_every_planned_accepted_sample_matches_its_independent_values(case):
    result = evaluate_sampling_case(case['id'])
    for wanted in case['expected']['metrics']:
        subject = wanted['subject']
        values = {
            row.name: row
            for row in result.metrics
            if row.subject.kind == subject['kind']
            and row.subject.owner_mac == subject['owner_mac']
            and row.subject.bssid == subject.get('bssid')
            and row.subject.port_index == subject.get('port_index')
        }
        for key, expected in wanted.items():
            if (
                key.startswith('delta_')
                or key.endswith('_per_second')
                or key == ('retry_attempt_ratio_percent')
            ):
                assert key in values
                assert values[key].value == expected
        if wanted['interval_validity'] == 'Unknown':
            assert all(value.validity == 'Unknown' for value in values.values())
            assert all(value.reason == wanted['reason'] for value in values.values())
        else:
            primary = values.get('tx_packets_per_second', values.get('rx_bytes_per_second'))
            assert primary is not None
            assert primary.validity == 'Valid'
            assert primary.elapsed_seconds == wanted['elapsed_seconds']


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('9007199254740993', 9007199254740993),
        (42, 42),
        (42.0, 42),
        (Decimal('42.000'), 42),
        (True, None),
        (-1, None),
        (1.5, None),
        (float('nan'), None),
        (float('inf'), None),
        ('1.5', None),
        ('-1', None),
        ('１２', None),
        (float(2**54), None),
        (None, None),
    ],
)
def test_counter_parser_only_accepts_exact_nonnegative_integral_values(value, expected):
    from unifi_mapper.diagnostics.ap_room.sampling import parse_counter

    assert parse_counter(value) == expected
