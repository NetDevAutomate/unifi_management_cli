"""Pure composition of collected facts, independent analyses and report provenance."""

from collections.abc import Mapping
from datetime import timedelta
from unifi_mapper.diagnostics.ap_room.attachment import evaluate_attachment
from unifi_mapper.diagnostics.ap_room.clients import ClientEvidenceAnalyzer
from unifi_mapper.diagnostics.ap_room.evidence import (
    AuditEvidence,
    EvidenceRef,
    FrozenJSON,
    SourceStatus,
    SourceSummary,
    Subject,
)
from unifi_mapper.diagnostics.ap_room.freshness import evaluate_freshness
from unifi_mapper.diagnostics.ap_room.history import mac_or_none
from unifi_mapper.diagnostics.ap_room.ports import CapabilityCatalogue
from unifi_mapper.diagnostics.ap_room.report import (
    APRoomReport,
    Finding,
    HistoryAssessment,
    SamplingAssessment,
    WanAssessment,
    WlanAssessment,
)
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy
from unifi_mapper.diagnostics.ap_room.sampling import SampleEvaluator
from unifi_mapper.diagnostics.ap_room.upgrade import (
    UpgradeEvaluator,
    from_audit_evidence,
    wan_context,
)


_HISTORY = frozenset(
    {'stat_event', 'alarms', 'device_alert', 'admin_activity', 'update_alert', 'client_alert'}
)


def _status(sources: tuple[SourceSummary, ...]) -> SourceStatus:
    if not sources or all(source.status == 'Unknown' for source in sources):
        return 'Unknown'
    return 'Complete' if all(source.status == 'Complete' for source in sources) else 'Partial'


def build_report(
    evidence: AuditEvidence, catalogue: CapabilityCatalogue, policy: AuditPolicy
) -> APRoomReport:
    """Compose the same immutable report for CLI, MCP and human presentation."""
    request, target = evidence.request, evidence.target
    subject = Subject(kind='ap', owner_mac=target.mac, site=target.site)
    baseline = evidence.snapshots[0]
    latest = evidence.snapshots[-1]
    history_sources = tuple(source for source in evidence.sources if source.id in _HISTORY)
    history_status = _status(history_sources)
    clients_status = _status(
        tuple(source for source in evidence.sources if source.id == 'clients')
    )
    until = latest.received_at
    as_of = max(
        (source.ended_at for source in evidence.sources if source.ended_at is not None),
        default=until,
    )
    clients = ClientEvidenceAnalyzer(policy).analyze(
        evidence.clients,
        evidence.associations,
        site=target.site,
        target_mac=target.mac,
        since=until - timedelta(hours=request.history_hours),
        until=until,
        include_clients=request.include_clients,
        history_status=history_status,
        clients_status=clients_status,
        as_of=max(until, as_of),
    )
    if request.sample_seconds:
        followup = evidence.snapshots[1] if len(evidence.snapshots) > 1 else None
        missing = next(
            (
                source.stop_reason
                for source in evidence.sources
                if source.id == 'followup_devices' and source.stop_reason
            ),
            'source_timeout',
        )
        sampling = SampleEvaluator(policy).evaluate(
            baseline,
            followup,
            target.mac,
            changes=evidence.changes,
            missing_reason=missing,
        )
    else:
        sampling = SamplingAssessment()
    latest_target = next(
        (row for row in latest.devices if mac_or_none(row.get('mac')) == target.mac), None
    )
    radios: tuple[FrozenJSON, ...] = ()
    if latest_target is not None:
        raw_radios = latest_target.get('radio_table_stats', ())
        if isinstance(raw_radios, (tuple, list)):
            radios = tuple(
                FrozenJSON(
                    {
                        key: row.get(key)
                        for key in ('radio', 'channel', 'cu_total', 'num_sta', 'tx_power')
                    }
                )
                for row in raw_radios
                if isinstance(row, Mapping)
            )
    sampling = sampling.model_copy(update={'current_radios': radios})
    upgrade_input = from_audit_evidence(evidence, clients, policy)
    current_match = catalogue.lookup(target.model or '')
    comparison = (
        UpgradeEvaluator(catalogue, policy).evaluate(upgrade_input, request)
        if request.compare_model
        else None
    )
    candidate = (
        catalogue.lookup(request.compare_model).entry
        if request.compare_model
        else current_match.entry
    )
    attachment = evaluate_attachment(
        candidate,
        upgrade_input.attachment,
        upgrade_input.power,
        subject,
        until,
        policy,
        upgrade_input.candidate_power,
        upgrade_input.replacement_ap_mac,
    )
    # Attachment facts remain useful without replacement-only requirements.
    if not request.compare_model:
        attachment = attachment.model_copy(update={'requirements': ()})
    wlans = WlanAssessment(
        status=_status(
            tuple(
                source
                for source in evidence.sources
                if source.id in ('wlans', 'ap_groups', 'networks')
            )
        ),
        facts=FrozenJSON(
            {
                'ssids': tuple(
                    {
                        'name': row.get('name'),
                        'enabled': row.get('enabled'),
                        'bands': row.get('wlan_bands'),
                        'selection': row.get('ap_group_mode'),
                        'mlo_enabled': row.get('mlo_enabled'),
                    }
                    for row in evidence.wlans
                )
            }
        ),
        requirements=tuple(
            r for r in comparison.requirements if r.feature in ('existing_wlan', 'six_ghz', 'mlo')
        )
        if comparison
        else (),
    )
    wan_facts, _ = wan_context(upgrade_input, subject)
    wan = WanAssessment(
        status=_status(tuple(source for source in evidence.sources if source.id == 'health')),
        facts=wan_facts,
        observed_at=upgrade_input.wan.run_time,
        age_seconds=wan_facts.get('wan_age_seconds'),
    )
    rows = evidence.records.get('history', ())
    history_records = tuple(FrozenJSON(row) for row in rows if isinstance(row, Mapping))
    omitted = sum(max(0, source.matching - source.retained) for source in history_sources)
    history = HistoryAssessment(
        status=history_status,
        records=history_records,
        match_rows_omitted=omitted,
        retention_coverage='Unknown',
        facts=FrozenJSON(
            {
                'requested_hours': request.history_hours,
                'observed_visitors_are_not_peak_concurrency': True,
            }
        ),
    )
    findings: list[Finding] = []
    if latest_target is None:
        findings.append(
            Finding(
                code='TARGET_NOT_IN_LATEST_SNAPSHOT',
                subject=subject,
                severity='warning',
                explanation='The target is absent from the latest device list.',
            )
        )
    else:
        freshness = evaluate_freshness(latest_target, latest.received_at, policy)
        if freshness.validity != 'Valid':
            findings.append(
                Finding(
                    code='AP_TELEMETRY_UNRELIABLE',
                    subject=subject,
                    severity='warning',
                    explanation=(
                        f'Target telemetry cannot establish a current state: {freshness.reason}.'
                    ),
                    evidence_refs=(f'{latest.id}:{target.mac}',),
                )
            )
    recent_changes = tuple(
        change
        for change in evidence.changes
        if change.owner_mac == target.mac
        and change.observed_at >= baseline.received_at - timedelta(minutes=30)
    )
    if recent_changes:
        witness = max(
            recent_changes,
            key=lambda change: (change.observed_at, change.source_id, change.evidence_refs),
        )
        witness_refs = sorted(
            witness.evidence_refs,
            key=lambda ref: (not ref.startswith(f'{witness.source_id}:'), ref),
        )[:1]
        findings.append(
            Finding(
                code='RECENT_CONFIGURATION_CHANGE',
                subject=subject,
                severity='info',
                explanation=(
                    'Recent configuration changes limit how representative the snapshot is.'
                ),
                evidence_refs=tuple(witness_refs),
                limitations=('Correlation does not prove why a client disconnected.',),
            )
        )
    if radios:
        findings.append(
            Finding(
                code='RADIO_UTILISATION_CAVEAT',
                subject=subject,
                severity='info',
                explanation='Reported channel utilisation alone does not prove congestion.',
                limitations=(
                    'Use interval traffic/retry evidence; '
                    'short samples do not establish peak demand.',
                ),
            )
        )
    references = {reference.id: reference for reference in evidence.evidence}
    sources = list(evidence.sources)
    if comparison:
        for model in (request.compare_model, target.model):
            match = catalogue.lookup(model or '')
            if match.entry is not None:
                reference_id = f'catalogue:{match.entry.model}'
                references[reference_id] = EvidenceRef(
                    id=reference_id,
                    source_id='catalogue',
                    field_path=match.entry.model,
                    subject=Subject(kind='model', id=match.entry.model),
                    quality='catalogue',
                )
        sources.append(
            SourceSummary(
                id='catalogue',
                kind='catalogue',
                path='ap-capabilities.v1.yaml',
                status='Complete' if candidate else 'Unknown',
                stop_reason='bundled_resource',
            )
        )
    return APRoomReport(
        request=request,
        execution=evidence.execution,
        target=target,
        capture=evidence.capture,
        sources=tuple(sources),
        clients=clients,
        history=history,
        sampling=sampling,
        attachment=attachment,
        wlans=wlans,
        wan=wan,
        comparison=comparison,
        findings=tuple(findings),
        evidence=tuple(references.values()),
        errors=evidence.errors,
        sanitised_paths=evidence.sanitised_paths,
    )
