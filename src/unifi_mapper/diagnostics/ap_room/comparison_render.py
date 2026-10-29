"""Present paired AP observations within a separate UTF-8 output budget."""

import html
import re
from typing import TYPE_CHECKING, Any
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.diagnostics.ap_room.report import Truncation


if TYPE_CHECKING:
    from unifi_mapper.diagnostics.ap_room.compare import RoomComparisonReport


def _omissions(truncation: Truncation) -> str:
    """Summarize each kind of discarded detail without merging unlike counts."""
    return ', '.join(
        f'{count} {unit}'
        for count, unit in (
            (truncation.rows_omitted, 'rows'),
            (truncation.evidence_omitted, 'evidence references'),
            (truncation.text_omitted, 'text characters'),
        )
        if count
    )


def render_comparison(report: 'RoomComparisonReport', *, markdown: bool = False) -> str:
    """Keep identities, source status and caveats when optional presentation cannot fit.

    The byte count applies after escaping. Remove whole metric blocks first, then radio
    rows, so no displayed metric loses its validity or owner window to a partial cut.
    """

    def label(value: Any) -> str:
        text = 'Unknown' if value is None else ' '.join(str(value).split())
        return re.sub(r'([\\`*_\[\]|])', r'\\\1', html.escape(text)) if markdown else text

    names = ('First AP', 'Second AP')
    rooms = (report.left, report.right)
    header = [f'{"# " if markdown else ""}Room comparison']
    for name, room in zip(names, rooms, strict=True):
        header.append(
            f'{name}: {label(room.target.name or room.target.mac)}; '
            f'model: {label(room.target.model)}; MAC: {label(room.target.mac)}; '
            f'site: {label(room.target.site)}'
        )
    header.extend(
        [
            f'Execution: {report.execution}; shared device snapshots: '
            f'{report.capture.accepted_device_snapshots}',
            f'Baseline received: {report.capture.baseline_received_at.isoformat()}',
        ]
    )
    if report.capture.followup_received_at is not None:
        header.append(f'Follow-up received: {report.capture.followup_received_at.isoformat()}')

    radios: list[str] = []
    footer: list[str] = []
    for name, room in zip(names, rooms, strict=True):
        clients = 'Unknown' if room.current_clients is None else str(room.current_clients)
        if room.current_clients is not None and room.current_clients_is_lower_bound:
            clients = f'at least {clients}'
        port = room.attachment
        header.extend(
            [
                '',
                f'{name} observations:',
                f'Owner telemetry: {room.freshness.validity} ({label(room.freshness.reason)})',
                f'Observed clients: {clients}; source: {room.clients_status}',
                f'Observed bands: {label(", ".join(room.bands) or None)}',
                f'Port: {label(port.get("switch_mac"))} / {label(port.get("port_index"))}',
                f'Negotiated link: {label(port.get("negotiated_mbps"))} Mbps; '
                f'configured cap: {label(port.get("configured_cap_mbps"))} Mbps; '
                f'port capability: {label(port.get("local_port_max_mbps"))} Mbps',
                f'Attachment: {label(port.get("status"))} ({label(port.get("reason"))}); '
                f'sampling: {room.sampling_status}',
            ]
        )
        if room.sampling_reasons:
            header.append(f'Sampling reasons: {label(", ".join(room.sampling_reasons))}')
        for radio in room.radios:
            radios.append(
                f'- {name} radio {label(radio.get("band") or radio.get("radio"))}: '
                f'channel {label(radio.get("channel"))}; '
                f'utilisation {label(radio.get("channel_utilisation_percent"))}; '
                f'stations {label(radio.get("station_count"))}'
            )
        if omitted := _omissions(room.upstream_truncation):
            footer.append(f'{name} source audit omitted: {omitted}.')

    metrics: list[str] = []
    for row in report.metrics:
        block = [
            '',
            f'{label(row.name)} ({label(row.band or row.scope)}'
            f'{", WLAN " + label(row.wlan_id) if row.wlan_id else ""})',
        ]
        for name, metric, window in (
            (names[0], row.left, row.left_window),
            (names[1], row.right, row.right_window),
        ):
            value = (
                'Unknown'
                if metric is None or metric.value is None
                else f'{metric.value:g} {metric.unit}'
            )
            reason = (metric.reason or metric.validity) if metric is not None else 'metric_missing'
            block.append(f'- {name}: {label(value)} ({label(reason)})')
            if window is not None:
                block.append(
                    f'  Owner window: {window.started_at.isoformat()} to '
                    f'{window.ended_at.isoformat()}'
                )
        if row.delta_right_minus_left is not None:
            block.append(
                f'Right minus left: {row.delta_right_minus_left:g} {label(row.delta_unit)}'
            )
        else:
            block.append(f'Difference not calculated: {label(row.reason)}')
        metrics.append('\n'.join(block))

    for source in report.sources:
        footer.append(
            f'Source {label(source.id)}: '
            f'{source.left.status if source.left else "Unknown"} / '
            f'{source.right.status if source.right else "Unknown"}'
        )
    if omitted := _omissions(report.truncation):
        footer.append(f'Optional detail omitted: {omitted}.')
    footer.extend(f'Limitation: {label(note)}' for note in report.limitations)

    configured_limit = report.truncation.output_byte_limit
    limit = configured_limit if configured_limit is not None else 64 * 1024
    omitted_metrics = omitted_radios = 0
    while True:
        notice = (
            [
                f'Rendered detail omitted: {omitted_metrics} metric blocks, '
                f'{omitted_radios} radio rows.'
            ]
            if omitted_metrics or omitted_radios
            else []
        )
        rendered = '\n'.join([*header, *radios, *metrics, *notice, *footer])
        if len(rendered.encode('utf-8')) <= limit:
            return rendered
        if metrics:
            metrics.pop()
            omitted_metrics += 1
        elif radios:
            radios.pop()
            omitted_radios += 1
        else:
            raise ToolError(
                message='Mandatory room comparison presentation exceeds the report byte budget',
                error_code='RESULT_TOO_LARGE',
            )
