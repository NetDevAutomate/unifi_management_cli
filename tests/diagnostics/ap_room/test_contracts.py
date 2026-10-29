"""Public contracts shared by the AP audit collector and evaluators."""

import pytest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pydantic import ValidationError


def test_request_preserves_exact_money_and_rejects_bad_bounds():
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest, Money

    request = AuditRequest(ap='AP A', budget=Money(amount='200.01', currency='gbp'))
    assert request.budget.amount == Decimal('200.01')
    assert request.budget.model_dump(mode='json') == {'amount': '200.01', 'currency': 'GBP'}
    for invalid in (1, 29, 181, -1, True, 30.5):
        with pytest.raises(ValidationError):
            AuditRequest(ap='AP A', sample_seconds=invalid)
    for invalid in ('-0.01', 'NaN', 'Infinity', 0.1, True):
        with pytest.raises(ValidationError):
            Money(amount=invalid, currency='GBP')


def test_snapshot_owns_deeply_immutable_sanitised_records_and_exact_counters():
    from unifi_mapper.diagnostics.ap_room.evidence import DeviceSnapshot

    now = datetime(2026, 10, 29, tzinfo=timezone.utc)
    records = [
        {
            'mac': '02:00:00:00:01:01',
            'vap_table': [{'tx_packets': '9007199254740993', 'tx_bytes': 9007199254740995}],
            'x_authkey': 'never-publish',
        }
    ]
    snapshot = DeviceSnapshot(
        id='baseline',
        site='default',
        requested_at=now,
        received_at=now,
        requested_monotonic=1.0,
        received_monotonic=2.0,
        devices=records,
    )
    records[0]['vap_table'][0]['tx_packets'] = '0'
    raw = snapshot.devices[0]
    assert raw['vap_table'][0]['tx_packets'] == '9007199254740993'
    assert raw['vap_table'][0]['tx_bytes'] == 9007199254740995
    assert 'x_authkey' not in raw
    assert snapshot.sanitised_paths == ('baseline.devices[0].x_authkey',)
    with pytest.raises(TypeError):
        raw['vap_table'][0]['tx_packets'] = '0'
    owned = raw.to_dict()
    owned['vap_table'][0]['tx_packets'] = '0'
    assert raw['vap_table'][0]['tx_packets'] == '9007199254740993'
    assert snapshot.model_dump(mode='json')['devices'][0]['vap_table'][0] == {
        'tx_packets': '9007199254740993',
        'tx_bytes': 9007199254740995,
    }
    assert DeviceSnapshot.model_json_schema()['properties']['devices']['type'] == 'array'


def test_report_is_safe_on_normal_serialization_and_resolves_provenance(monkeypatch):
    from unifi_mapper.diagnostics.ap_room.evidence import EvidenceRef, Subject, TargetIdentity
    from unifi_mapper.diagnostics.ap_room.report import APRoomReport, Finding, ResultSection
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest

    monkeypatch.setenv('UNIFI_PASSWORD', 'sensitive-env-value')
    subject = Subject(kind='ap', owner_mac='02:00:00:00:01:01', site='default')
    report = APRoomReport(
        request=AuditRequest(ap='AP A'),
        target=TargetIdentity(site='default', mac='02:00:00:00:01:01'),
        wan=ResultSection(
            status='Partial',
            facts={
                'nested': {
                    'token': 'do-not-leak',  # pragma: allowlist secret
                    'note': 'sensitive-env-value',
                }
            },
        ),
        findings=(
            Finding(
                code='AP_OBSERVED',
                subject=subject,
                severity='info',
                explanation='AP read successfully',
                evidence_refs=('source.ap',),
            ),
        ),
        evidence=(EvidenceRef(id='source.ap', source_id='devices', subject=subject),),
    )
    out = report.model_dump(mode='json')
    assert out == report.to_json_dict()
    assert 'do-not-leak' not in report.model_dump_json()
    assert 'sensitive-env-value' not in report.model_dump_json()
    assert out['sanitised_paths'] == ['wan.facts.nested.note', 'wan.facts.nested.token']
    assert out['evidence'][0]['id'] == 'source.ap'
    assert APRoomReport.model_validate(out).to_json_dict() == out
    with pytest.raises(ValidationError, match='unresolved evidence'):
        APRoomReport(
            request=AuditRequest(ap='AP A'),
            target=report.target,
            findings=report.findings,
        )


def test_source_page_normalizes_list_payload_and_sanitizes_error_before_publication(monkeypatch):
    from unifi_mapper.diagnostics.ap_room.evidence import SourcePage

    monkeypatch.setenv('UNIFI_PASSWORD', 'source-password-value')
    now = datetime(2026, 10, 29, tzinfo=timezone.utc)
    page = SourcePage(
        source_id='events',
        path='stat/event',
        status='Partial',
        started_at=now,
        ended_at=now,
        started_monotonic=2,
        ended_monotonic=3,
        payload=[
            {
                'key': 'connected',
                'api_token': 'source-secret',  # pragma: allowlist secret
                'mac': '02:00:00:00:01:01',
            }
        ],
        error='request failed using source-password-value; password=another-secret',
    )
    assert page.payload.to_dict() == {'data': [{'key': 'connected', 'mac': '02:00:00:00:01:01'}]}
    assert 'source-password-value' not in page.error
    assert 'another-secret' not in page.error
    assert page.sanitised_paths == ('events.data[0].api_token', 'events.error')
    assert page.model_dump(mode='json')['status'] == 'Partial'


def test_measurements_reject_boolean_nonfinite_and_unknown_numeric_values():
    from unifi_mapper.diagnostics.ap_room.evidence import Subject
    from unifi_mapper.diagnostics.ap_room.report import Measurement

    arguments = {
        'name': 'tx_packets_per_second',
        'subject': Subject(kind='ap', owner_mac='02:00:00:00:01:01'),
        'unit': 'packets/s',
        'validity': 'Valid',
    }
    for invalid in (True, False, float('nan'), float('inf')):
        with pytest.raises(ValidationError):
            Measurement(value=invalid, **arguments)
    arguments['validity'] = 'Unknown'
    with pytest.raises(ValidationError, match='unknown measurement'):
        Measurement(value=0, **arguments)
    missing = Measurement(value=None, reason='required_counter_missing', **arguments)
    assert missing.model_dump(mode='json')['value'] is None


@pytest.mark.parametrize(
    'overrides',
    [
        {'ap': ''},
        {'ap': ' '},
        {'ap': 'a' * 129},
        {'history_hours': 0},
        {'history_hours': 169},
        {'history_hours': True},
        {'compare_model': ' '},
        {'compare_model': 'a' * 65},
        {'include_clients': ['not-a-mac']},
        {'include_clients': [f'02:00:00:00:00:{index:02x}' for index in range(21)]},
        {'quoted_at': '2026-10-29'},
        {'installation': {'lan_destination': '192.0.2.1'}},
        {'installation': {'mounting': 'desk'}},
        {'price_quote': {'amount': '12', 'currency': 'US'}},
        {'price_quote': {'amount': '12', 'currency': 'USD', 'includes_tax': 'yes'}},
    ],
)
def test_invalid_request_is_rejected_as_a_value_before_any_service_exists(overrides):
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest

    with pytest.raises(ValidationError):
        AuditRequest.model_validate({'ap': 'AP A', **overrides})


def test_client_assertions_are_owned_normalized_and_deduplicated():
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest

    clients = ['0200.0000.000A', '02:00:00:00:00:0a']
    request = AuditRequest(ap='AP A', include_clients=clients)
    clients.append('02:00:00:00:00:0b')
    assert request.include_clients == ('02:00:00:00:00:0a',)
    with pytest.raises(ValidationError):
        request.ap = 'AP B'


def test_dates_require_timezone_and_report_schema_matches_canonical_json():
    from jsonschema import Draft202012Validator
    from unifi_mapper.diagnostics.ap_room.evidence import SourceSummary, TargetIdentity
    from unifi_mapper.diagnostics.ap_room.report import APRoomReport
    from unifi_mapper.diagnostics.ap_room.request import AuditRequest, PriceQuote

    with pytest.raises(ValidationError, match='timezone'):
        PriceQuote(amount='10', currency='GBP', supplied_at=datetime(2026, 10, 29))
    quote = PriceQuote(
        amount='10',
        currency='GBP',
        supplied_at=datetime(2026, 10, 29, 14, tzinfo=timezone(timedelta(hours=2))),
    )
    assert quote.supplied_at == datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
    assert quote.quoted_at is None
    report = APRoomReport(
        request=AuditRequest(ap='AP A', price_quote=quote),
        target=TargetIdentity(site='default', mac='02:00:00:00:01:01'),
        sources=(
            SourceSummary(
                id='clients',
                kind='controller',
                path='stat/sta',
                status='Unknown',
                http_status=403,
                stop_reason='source_failure',
            ),
        ),
    )
    Draft202012Validator(APRoomReport.model_json_schema()).validate(report.to_json_dict())
    assert report.sources[0].http_status == 403
    assert report.sources[0].status == 'Unknown'


def test_package_exports_the_public_facade_and_binding():
    from unifi_mapper.diagnostics import ap_room

    assert callable(ap_room.audit_ap_room)
    assert callable(ap_room.APRoomAuditor)
