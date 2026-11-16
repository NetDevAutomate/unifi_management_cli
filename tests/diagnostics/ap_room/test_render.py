"""Safe, bounded reports preserve meaning and evidence references."""

import json
import pytest
from unifi_mapper.diagnostics.ap_room.evidence import EvidenceRef, Subject, TargetIdentity
from unifi_mapper.diagnostics.ap_room.report import APRoomReport, Finding, HistoryAssessment
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, AuditRequest


def make_report(name='AP A'):
    return APRoomReport(
        request=AuditRequest(ap='AP A'),
        target=TargetIdentity(site='default', mac='02:00:00:00:01:01', name=name),
        history=HistoryAssessment(
            status='Complete',
            records=(
                {'evidence_id': 'event:1', 'message': 'A' * 200},
                {'evidence_id': 'event:2', 'message': 'B' * 200},
            ),
        ),
        evidence=(
            EvidenceRef(id='event:1', source_id='events', subject=Subject(kind='event')),
            EvidenceRef(id='event:2', source_id='events', subject=Subject(kind='event')),
        ),
        findings=(
            Finding(
                code='KEPT_FACT',
                subject=Subject(kind='ap'),
                severity='info',
                explanation='This conclusion still needs its clipped proof.',
                evidence_refs=('event:2',),
            ),
        ),
    )


def test_row_clipping_keeps_proof_markers_and_reports_omissions():
    from unifi_mapper.diagnostics.ap_room.render import finalize_report

    report = finalize_report(make_report(), AuditPolicy(max_retained_events=1, text_limit=64))
    assert len(report.history.records) == 1
    assert report.history.match_rows_omitted == 1
    assert report.evidence[1].retention == 'clipped'
    assert report.to_json_dict() == report.model_dump(mode='json')


def test_tiny_budget_errors_instead_of_truncating_json():
    from unifi_mapper.core.utils.errors import ToolError
    from unifi_mapper.diagnostics.ap_room.render import finalize_report

    with pytest.raises(ToolError) as error:
        finalize_report(make_report(), AuditPolicy(max_output_bytes=50))
    assert error.value.error_code == 'RESULT_TOO_LARGE'


def test_markdown_does_not_interpret_controller_label():
    from unifi_mapper.diagnostics.ap_room.render import render_report

    text = render_report(
        make_report('[click](https://invalid.example)\n# injected'), markdown=True
    )
    assert '[click](' not in text
    assert '\n# injected' not in text


def test_exact_encoded_budget_and_counts():
    from unifi_mapper.diagnostics.ap_room.render import finalize_report

    report = finalize_report(make_report(), AuditPolicy(max_output_bytes=10000))
    encoded = json.dumps(report.to_json_dict(), separators=(',', ':'), ensure_ascii=False).encode()
    assert report.truncation.encoded_bytes == len(encoded)
    assert len(encoded) <= 10000


def test_large_history_prunes_unused_proofs_but_keeps_required_clipped_evidence():
    from unifi_mapper.diagnostics.ap_room.render import finalize_report
    from unifi_mapper.diagnostics.ap_room.report import Finding

    references = tuple(
        EvidenceRef(
            id=f'events:{index}',
            source_id='events',
            subject=Subject(kind='event'),
            field_path='a-real-controller-record-' + 'x' * 100,
            retention='retained' if index < 200 else 'clipped',
        )
        for index in range(2000)
    )
    report = APRoomReport(
        request=AuditRequest(ap='AP A'),
        target=TargetIdentity(site='default', mac='02:00:00:00:01:01', name='AP A'),
        history=HistoryAssessment(
            status='Partial',
            records=tuple(
                {'evidence_id': f'events:{index}', 'message': 'an observed event'}
                for index in range(200)
            ),
        ),
        findings=(
            Finding(
                code='KNOWN_CHANGE',
                subject=Subject(kind='ap'),
                severity='warning',
                explanation='Required fact must survive clipping.',
                evidence_refs=('events:1999',),
            ),
        ),
        evidence=references,
    )
    final = finalize_report(report, AuditPolicy())
    assert final.findings[0].evidence_refs == ('events:1999',)
    assert any(r.id == 'events:1999' and r.retention == 'clipped' for r in final.evidence)
    assert len(final.evidence) < 300
    assert final.truncation.evidence_omitted > 0
