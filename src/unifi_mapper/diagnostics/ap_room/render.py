"""Bounded canonical reports and presentation without new domain conclusions."""

import json
import re
from typing import Any
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.diagnostics.ap_room.report import APRoomReport
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy


# These strings participate in identity/schema/validation rather than presentation.
_ID_FIELDS = frozenset(
    {
        'id',
        'source_id',
        'evidence_id',
        'evidence_refs',
        'field_path',
        'mac',
        'owner_mac',
        'bssid',
        'site',
        'key',
        'feature',
        'name',
        'amount',
        'currency',
        'ap',
        'path',
        'candidate_model',
        'current_model',
        'quoted_at',
        'supplied_at',
    }
)


def _size(data: dict[str, Any]) -> int:
    return len(
        json.dumps(data, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    )


def finalize_report(report: APRoomReport, policy: AuditPolicy) -> APRoomReport:
    """Limit optional detail while preserving known blockers and every proof reference."""
    data = report.to_json_dict()
    trunc = data['truncation']
    trunc.update(
        row_limit=policy.max_retained_events,
        text_limit=policy.text_limit,
        output_byte_limit=policy.max_output_bytes,
    )
    clipped_ids: set[str] = set()

    def drop_record(section: str) -> bool:
        records = data[section].get('records', [])
        if not records:
            return False
        removed = records.pop()
        reference = removed.get('evidence_id') if isinstance(removed, dict) else None
        if isinstance(reference, str):
            clipped_ids.add(reference)
        trunc['rows_omitted'] += 1
        if section == 'history':
            data[section]['match_rows_omitted'] += 1
        data[section]['status'] = 'Partial'
        if 'output_clipped' not in data[section]['reasons']:
            data[section]['reasons'].append('output_clipped')
        return True

    for section, limit in [
        ('history', policy.max_retained_events),
        ('clients', policy.max_clients),
    ]:
        while len(data[section].get('records', [])) > limit:
            drop_record(section)

    def trim(value: Any, field: str = '') -> Any:
        if isinstance(value, dict):
            return {key: trim(child, key) for key, child in value.items()}
        if isinstance(value, list):
            return [trim(child, field) for child in value]
        if isinstance(value, str) and field not in _ID_FIELDS:
            limit = policy.event_text_limit if field == 'message' else policy.text_limit
            if len(value) > limit:
                trunc['text_omitted'] += len(value) - limit
                return value[:limit]
        return value

    # The truncation object is updated separately, not traversed while being counted.
    data = {key: trim(value, key) if key != 'truncation' else value for key, value in data.items()}
    data['truncation'] = trunc

    def prune_unused_proofs() -> None:
        required: set[str] = set()

        def visit(value: Any) -> None:
            if isinstance(value, dict):
                required.update(
                    ref for ref in value.get('evidence_refs', ()) if isinstance(ref, str)
                )
                if isinstance(value.get('evidence_id'), str):
                    required.add(value['evidence_id'])
                for key, child in value.items():
                    if key != 'evidence':
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(data)
        for ref in data['evidence']:
            if (
                ref['subject'].get('owner_mac') == data['target']['mac']
                and ref['subject']['kind'] == 'device'
            ):
                required.add(ref['id'])
        before = len(data['evidence'])
        data['evidence'] = [ref for ref in data['evidence'] if ref['id'] in required]
        trunc['evidence_omitted'] += before - len(data['evidence'])

    prune_unused_proofs()
    while _size(data) > policy.max_output_bytes:
        if not (drop_record('history') or drop_record('clients')):
            raise ToolError(
                message='Mandatory audit summary exceeds the report byte budget',
                error_code='RESULT_TOO_LARGE',
            )
        prune_unused_proofs()
    for reference in data['evidence']:
        if reference['id'] in clipped_ids:
            reference['retention'] = 'clipped'
    for _ in range(8):
        size = _size(data)
        if trunc['encoded_bytes'] == size:
            break
        trunc['encoded_bytes'] = size
    if _size(data) > policy.max_output_bytes:
        # Metadata itself must fit; never publish a truncated JSON document.
        raise ToolError(
            message='Mandatory audit summary exceeds the report byte budget',
            error_code='RESULT_TOO_LARGE',
        )
    return APRoomReport.model_validate(data)


def _label(value: Any, markdown: bool) -> str:
    text = ' '.join(str(value).split())
    if markdown:
        text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        text = re.sub(r'([\\`*_{}\[\]()#+.!|>-])', r'\\\1', text)
    return text


def render_report(report: APRoomReport, *, markdown: bool = False) -> str:
    """Render only the report's observations, prerequisites and limitations."""

    def label(value: Any) -> str:
        return _label(value, markdown)

    heading = '# ' if markdown else ''
    lines = [
        f'{heading}AP audit: {label(report.target.name or report.target.mac)}',
        f'Identity: {label(report.target.mac)} ({label(report.target.model or "unknown model")})',
        f'Execution: {report.execution}; accepted device snapshots: '
        f'{report.capture.accepted_device_snapshots}',
        f'Clients: {report.clients.status}; observed on target: '
        f'{len(report.clients.current_on_target)}; '
        f'recent visitors: {len(report.clients.recent_visitors)}',
        f'History: {report.history.status}; '
        f'retention coverage: {report.history.retention_coverage}',
        f'Sampling: {report.sampling.status}',
    ]
    for radio in report.sampling.current_radios:
        lines.append(
            f'- Radio {label(radio.get("radio", "unknown"))}: '
            f'channel {label(radio.get("channel", "unknown"))}; '
            f'reported utilisation {label(radio.get("cu_total", "unknown"))}'
        )
    for metric in report.sampling.metrics:
        display = f'{metric.value:g} {metric.unit}' if metric.value is not None else 'Unknown'
        subject = metric.subject.bssid or metric.subject.port_index or metric.subject.owner_mac
        lines.append(
            f'- {label(subject)} {label(metric.name)}: {label(display)} '
            f'({label(metric.reason or metric.validity)})'
        )
    if report.comparison:
        comparison = report.comparison
        lines.extend(['', f'Upgrade: {label(comparison.candidate_model)} ({comparison.status})'])
        for group in comparison.features:
            lines.append(f'- {label(group.feature)}: {group.status}')
        for goal in comparison.goals:
            lines.append(f'- {goal.goal}: {goal.result}. {label(goal.explanation)}')
            for note in goal.limitations:
                lines.append(f'  Limitation: {label(note)}')
        actions = sorted({r.required_action for r in comparison.requirements if r.required_action})
        for action in actions:
            lines.append(f'- Required action: {label(action)}')
    for finding in report.findings:
        lines.append(f'- {finding.severity}: {label(finding.explanation)} [{finding.code}]')
    for source in report.sources:
        if source.status != 'Complete':
            lines.append(
                f'- Source {label(source.id)}: {source.status} '
                f'({label(source.stop_reason or "; ".join(source.reasons))})'
            )
    lines.append(
        f'Sanitised fields: {len(report.sanitised_paths)}; '
        f'detail rows omitted: {report.truncation.rows_omitted}'
    )
    return '\n'.join(lines)
