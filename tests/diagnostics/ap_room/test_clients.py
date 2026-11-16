import pytest
from client_scenarios import analyze_client_case, client_case, client_input
from datetime import timedelta
from unifi_mapper.diagnostics.ap_room.clients import ClientEvidenceAnalyzer
from unifi_mapper.diagnostics.ap_room.evidence import AssociationObservation, ClientObservation
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy


def test_upgrade_01_exact_band_evidence_demonstrates_a_recent_visitor():
    result = analyze_client_case('upgrade-01-exact-address-demonstrated-visitor')
    assert result.demonstrated_recent_visitor_count == 1
    assert result.recent_visitors == ('02:00:00:00:00:aa',)
    assert result.current_on_target == ()
    assert result.count_is_lower_bound is True
    assert result.six_ghz_opportunity == 'ObservedOpportunity'
    assert result.wifi7_demonstrated_addresses == ('02:00:00:00:00:aa',)


def test_upgrade_02_shared_hostname_never_joins_different_addresses():
    result = analyze_client_case('upgrade-02-shared-hostname-is-not-identity')
    assert result.demonstrated_recent_visitor_count == 0
    assert result.unknown_recent_visitor_count == 1
    capability = next(
        row for row in result.requirements if row.key.endswith('six_ghz_demonstrated')
    )
    assert capability.status == 'Unknown'
    assert capability.reason == 'NO_EXACT_ADDRESS_SIX_GHZ_EVIDENCE'


@pytest.mark.parametrize(
    'case_id',
    [
        'upgrade-01-exact-address-demonstrated-visitor',
        'upgrade-02-shared-hostname-is-not-identity',
        'upgrade-03-channel-alone-does-not-prove-band',
    ],
)
def test_client_planning_cases_preserve_independent_evidence_atoms(case_id):
    result = analyze_client_case(case_id)
    expected = client_case(case_id)['expected']
    actual = {row.key: row for row in result.requirements}
    for key, value in expected['atoms'].items():
        assert key in actual
        assert actual[key].status == value['status']
        assert actual[key].reason == value['reason']
    for key, value in expected['opportunities'].items():
        assert getattr(result, 'six_ghz_opportunity' if key == 'six_ghz' else key) == value


def test_current_visitor_and_caller_sets_stay_separate():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] += (
        ClientObservation(
            site=args['site'],
            mac='02:00:00:00:00:bb',
            ap_mac=args['target_mac'],
            active=True,
            wired=False,
            band='5GHz',
            observed_at=args['until'],
        ),
    )
    args['include_clients'] = ('02-00-00-00-00-CC',)
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.current_on_target == ('02:00:00:00:00:bb',)
    assert result.recent_visitors == ('02:00:00:00:00:aa',)
    assert result.caller_included == ('02:00:00:00:00:cc',)
    assert result.demonstrated_recent_visitor_count == 1


@pytest.mark.parametrize(
    ('wired', 'active'), [(None, True), (True, True), (False, False), (False, None)]
)
def test_inactive_or_unconfirmed_wireless_client_is_not_a_current_association(wired, active):
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (
        args['clients'][0].model_copy(
            update={
                'ap_mac': args['target_mac'],
                'wired': wired,
                'active': active,
            }
        ),
    )
    assert ClientEvidenceAnalyzer().analyze(**args).current_on_target == ()


def test_same_mac_on_another_site_cannot_demonstrate_capability():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (args['clients'][0].model_copy(update={'site': 'another-site'}),)
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.demonstrated_recent_visitor_count == 0
    assert result.unknown_recent_visitor_count == 1


def test_alternate_ap_text_mention_is_not_a_target_visit():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['associations'] = (
        args['associations'][0].model_copy(
            update={
                'ap_mac': '02:00:00:00:00:03',
                'event_kind': f'connected; message mentions {args["target_mac"]}',
            }
        ),
    )
    assert ClientEvidenceAnalyzer().analyze(**args).recent_visitors == ()


def test_out_of_window_visitors_are_excluded():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['associations'] = (
        args['associations'][0].model_copy(
            update={
                'observed_at': args['since'] - timedelta(seconds=1),
            }
        ),
    )
    assert ClientEvidenceAnalyzer().analyze(**args).recent_visitors == ()


def test_historical_explicit_band_is_capability_evidence_with_its_own_timestamp():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = ()
    args['associations'] = (
        args['associations'][0].model_copy(
            update={
                'band': '6e',
                'protocol': '802.11be',
            }
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.demonstrated_recent_visitor_count == 1
    assert result.wifi7_demonstrated_addresses == ('02:00:00:00:00:aa',)
    assert result.records[0]['observations'][0]['observed_at'] == (
        args['associations'][0].observed_at.isoformat()
    )


def test_unknown_sources_do_not_become_measured_zero_clients():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args.update(clients=(), associations=(), history_status='Unknown', clients_status='Unknown')
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.status == 'Unknown'
    assert result.demonstrated_recent_visitor_count is None
    assert result.unknown_recent_visitor_count is None
    assert result.six_ghz_opportunity == 'Unknown'


@pytest.mark.parametrize('protocol', ['be', 'BE', '802.11be', 'Wi-Fi 7', 'wifi7'])
def test_explicit_wifi7_aliases_do_not_imply_mlo(protocol):
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (args['clients'][0].model_copy(update={'protocol': protocol}),)
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.wifi7_demonstrated_addresses == ('02:00:00:00:00:aa',)
    mlo = next(row for row in result.requirements if row.key.endswith('mlo_demonstrated'))
    assert mlo.status == 'Unknown'


def test_explicit_mlo_operation_is_distinct_from_wifi7_protocol():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (args['clients'][0].model_copy(update={'mlo': True}),)
    result = ClientEvidenceAnalyzer().analyze(**args)
    mlo = next(row for row in result.requirements if row.key.endswith('mlo_demonstrated'))
    assert (mlo.status, mlo.reason) == ('Met', 'EXPLICIT_MLO_EVIDENCE')


def test_malformed_unrelated_client_identity_cannot_erase_valid_visitor_evidence():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] += (ClientObservation(site=args['site'], mac='not-a-mac', band='6GHz'),)
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.demonstrated_recent_visitor_count == 1
    assert 'invalid_client_identity' in result.reasons


def test_malformed_association_identity_is_an_explicit_history_gap():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['history_status'] = 'Complete'
    args['associations'] += (
        args['associations'][0].model_copy(update={'client_mac': 'not-a-mac'}),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.demonstrated_recent_visitor_count == 1
    assert result.count_is_lower_bound is True
    assert 'invalid_association_identity' in result.reasons


@pytest.mark.parametrize('timestamp', ['missing', 'future'])
def test_undated_or_future_client_does_not_prove_current_association_or_capability(timestamp):
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    observed_at = None if timestamp == 'missing' else args['until'] + timedelta(minutes=5)
    args['clients'] = (
        args['clients'][0].model_copy(
            update={
                'observed_at': observed_at,
                'ap_mac': args['target_mac'],
                'active': True,
                'wired': False,
                'mlo': True,
            }
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.current_on_target == ()
    assert result.demonstrated_recent_visitor_count == 0
    assert result.wifi7_demonstrated_addresses == ()
    assert all(
        row.status == 'Unknown'
        for row in result.requirements
        if row.key.endswith(('six_ghz_demonstrated', 'mlo_demonstrated'))
    )


def test_old_dated_capability_is_retained_without_counting_as_current():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    observed_at = args['until'] - timedelta(days=365)
    args['clients'] = (
        args['clients'][0].model_copy(
            update={
                'observed_at': observed_at,
                'ap_mac': args['target_mac'],
                'active': True,
                'wired': False,
            }
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.current_on_target == ()
    assert result.demonstrated_recent_visitor_count == 1
    assert result.wifi7_demonstrated_addresses == ('02:00:00:00:00:aa',)
    old = next(
        row
        for row in result.records[0]['observations']
        if row['observed_at'] == observed_at.isoformat()
    )
    assert old['freshness'] == 'Historical'
    assert old['age_seconds'] == 31536000


def test_current_association_freshness_uses_injected_policy_and_explicit_as_of():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (
        args['clients'][0].model_copy(
            update={
                'ap_mac': args['target_mac'],
                'active': True,
                'wired': False,
            }
        ),
    )
    analyzer = ClientEvidenceAnalyzer(AuditPolicy(freshness_seconds=10, future_skew_seconds=1))
    current = analyzer.analyze(**args, as_of=args['until'] + timedelta(seconds=10))
    stale = analyzer.analyze(**args, as_of=args['until'] + timedelta(seconds=11))
    assert current.current_on_target == ('02:00:00:00:00:aa',)
    assert stale.current_on_target == ()


def test_client_read_after_snapshot_can_use_its_later_as_of_without_changing_visitor_window():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args['clients'] = (
        args['clients'][0].model_copy(
            update={
                'observed_at': args['until'] + timedelta(seconds=30),
                'ap_mac': args['target_mac'],
                'active': True,
                'wired': False,
            }
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args, as_of=args['until'] + timedelta(seconds=30))
    assert result.current_on_target == ('02:00:00:00:00:aa',)
    assert result.recent_visitors == ('02:00:00:00:00:aa',)


def test_caller_inclusion_without_observations_does_not_establish_no_opportunity():
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    args.update(
        clients=(),
        associations=(),
        clients_status='Unknown',
        history_status='Unknown',
        include_clients=('02:00:00:00:00:aa',),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    assert result.six_ghz_opportunity == 'Unknown'
    assert result.caller_included == ('02:00:00:00:00:aa',)
    assert result.requirements
    assert all(row.status == 'Unknown' for row in result.requirements)


@pytest.mark.parametrize('reverse', [False, True])
def test_thousands_of_visits_keep_bounded_semantically_relevant_proofs(reverse):
    args = client_input('upgrade-01-exact-address-demonstrated-visitor')
    start = args['until'] - timedelta(hours=2)
    visits = [
        AssociationObservation(
            site=args['site'],
            client_mac='02:00:00:00:00:aa',
            ap_mac=args['target_mac'],
            event_kind='connected',
            observed_at=start + timedelta(seconds=index),
            band='6GHz' if index in (42, 1987) else '5GHz',
            protocol='be' if index == 1988 else 'ax',
            source_id='history',
            evidence_refs=(f'history:visit:{index}',),
        )
        for index in range(2000)
    ]
    args['associations'] = tuple(reversed(visits) if reverse else visits)
    args['clients'] = (
        ClientObservation(
            site=args['site'],
            mac='02:00:00:00:00:aa',
            ap_mac=args['target_mac'],
            active=True,
            wired=False,
            band='5GHz',
            protocol='ax',
            mlo=True,
            observed_at=args['until'] - timedelta(seconds=200),
            evidence_refs=('clients:mlo',),
        ),
        ClientObservation(
            site=args['site'],
            mac='02:00:00:00:00:aa',
            ap_mac=args['target_mac'],
            active=True,
            wired=False,
            band='5GHz',
            protocol='ax',
            mlo=False,
            observed_at=args['until'] - timedelta(seconds=10),
            evidence_refs=('clients:current',),
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    atoms = {row.key.rsplit('.', 1)[-1]: row for row in result.requirements}
    assert atoms['target_visit'].evidence_refs == ('history:visit:1999',)
    assert atoms['six_ghz_demonstrated'].evidence_refs == ('history:visit:1987',)
    assert atoms['mlo_demonstrated'].evidence_refs == ('clients:mlo',)
    assert all(atom.status == 'Met' for atom in atoms.values())
    assert result.demonstrated_recent_visitor_count == 1
    assert result.unknown_recent_visitor_count == 0
    assert result.count_is_lower_bound is True
    assert result.wifi7_demonstrated_addresses == ('02:00:00:00:00:aa',)
    record = result.records[0]
    assert len(record['evidence_refs']) <= 8
    assert len(result.evidence_refs) <= 8
    assert len(record['observations']) <= 8
    assert {'history:visit:1987', 'history:visit:1988', 'clients:current'} <= set(
        record['evidence_refs']
    )
    six_ghz = next(row for row in record['observations'] if row['band'] == '6GHz')
    assert six_ghz['observed_at'] == (start + timedelta(seconds=1987)).isoformat()
    assert record['observation_count'] == 2002
    assert record['observations_omitted'] >= 1994
    assert len(result.model_dump_json().encode()) < 20000


def test_unknown_client_claims_use_bounded_latest_source_evidence():
    args = client_input('upgrade-02-shared-hostname-is-not-identity')
    current = args['clients'][0]
    args['clients'] = (
        current.model_copy(
            update={
                'source_id': 'clients',
                'evidence_refs': tuple(f'other:{index}' for index in range(1000))
                + ('clients:latest',),
            }
        ),
    )
    result = ClientEvidenceAnalyzer().analyze(**args)
    capability = next(
        row for row in result.requirements if row.key.endswith('six_ghz_demonstrated')
    )
    assert capability.status == 'Unknown'
    assert capability.evidence_refs == ('clients:latest',)
    assert len(result.evidence_refs) <= 8
    assert all(len(row['evidence_refs']) <= 8 for row in result.records[0]['observations'])
