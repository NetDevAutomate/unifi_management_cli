"""Read-only, request-scoped comparison of two observed access points."""

import anyio
import asyncio
import json
from collections.abc import Mapping
from pydantic import Field, StrictFloat, StrictInt, ValidationError, model_validator
from typing import Any, Literal
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.diagnostics.ap_room.collector import select_ap
from unifi_mapper.diagnostics.ap_room.evidence import (
    Capture,
    ControllerQuery,
    EvidenceRef,
    FrozenJSON,
    SourcePage,
    SourceStatus,
    SourceSummary,
    Subject,
    TargetIdentity,
)
from unifi_mapper.diagnostics.ap_room.freshness import (
    FreshnessAssessment,
    evaluate_freshness,
    observation_time,
)
from unifi_mapper.diagnostics.ap_room.history import mac_or_none, object_rows
from unifi_mapper.diagnostics.ap_room.ports import AuditClock, ControllerReadPort
from unifi_mapper.diagnostics.ap_room.read_adapter import GuardedControllerReader, SystemAuditClock
from unifi_mapper.diagnostics.ap_room.report import (
    APRoomReport,
    Measurement,
    Truncation,
    _safe_report_dict,
)
from unifi_mapper.diagnostics.ap_room.request import (
    AuditPolicy,
    AuditRequest,
    FrozenModel,
    UTCDateTime,
)
from unifi_mapper.diagnostics.ap_room.sampling import normalize_band, parse_counter
from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor


class RoomObservation(FrozenModel):
    """Compact observations about one actual AP."""

    target: TargetIdentity
    captured_at: UTCDateTime
    freshness: FreshnessAssessment
    bands: tuple[str, ...] = ()
    radios: tuple[FrozenJSON, ...] = ()
    current_clients: int | None = Field(default=None, ge=0)
    clients_status: SourceStatus = 'Unknown'
    current_clients_is_lower_bound: bool = True
    client_evidence_refs: tuple[str, ...] = ()
    attachment: FrozenJSON = Field(default_factory=FrozenJSON)
    sampling_status: SourceStatus = 'NotRequested'
    sampling_reasons: tuple[str, ...] = ()
    execution: Literal['finished', 'deadline'] = 'finished'
    upstream_truncation: Truncation = Field(default_factory=Truncation)
    evidence_refs: tuple[str, ...] = ()


class ObservationWindow(FrozenModel):
    """The metric owner's observation times, independent of HTTP poll times."""

    started_at: UTCDateTime
    ended_at: UTCDateTime


class ComparedMetric(FrozenModel):
    """One paired observation; a missing or invalid value has no numeric delta."""

    name: str
    scope: str
    band: str | None = None
    wlan_id: str | None = None
    left: Measurement | None = None
    right: Measurement | None = None
    left_window: ObservationWindow | None = None
    right_window: ObservationWindow | None = None
    delta_right_minus_left: StrictInt | StrictFloat | None = None
    delta_unit: str | None = None
    reason: str


class SharedCapture(Capture):
    """Shared controller poll timestamps, without implying equal owner times."""

    baseline_received_at: UTCDateTime
    followup_received_at: UTCDateTime | None = None
    shared_source_ids: tuple[str, ...] = ()


class ComparedSource(FrozenModel):
    """Retain each AP's source coverage even when their filtered history differs."""

    id: str
    left: SourceSummary | None = None
    right: SourceSummary | None = None


class RoomComparisonReport(FrozenModel):
    """Two observed identities captured through shared controller reads."""

    schema_version: Literal[1] = 1
    execution: Literal['finished', 'deadline'] = 'finished'
    left: RoomObservation
    right: RoomObservation
    capture: SharedCapture
    metrics: tuple[ComparedMetric, ...] = ()
    sources: tuple[ComparedSource, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    limitations: tuple[str, ...] = (
        'These APs serve different clients and locations; this is not a controlled benchmark.',
        'Shared controller polls do not imply identical owner observation times.',
        'Observed differences do not establish a winner or predict coverage or throughput gains.',
        'Channel utilisation alone does not prove congestion; short samples do not show peak '
        'demand.',
    )
    truncation: Truncation = Field(default_factory=Truncation)
    sanitised_paths: tuple[str, ...] = ()

    @model_validator(mode='before')
    @classmethod
    def safe_construction(cls, value: Any) -> Any:
        """Apply the same secret and control-character boundary as single AP reports."""
        return _safe_report_dict(value) if isinstance(value, Mapping) else value

    @model_validator(mode='after')
    def resolve_evidence(self) -> 'RoomComparisonReport':
        """Prevent compacting either side from leaving dangling provenance."""
        references = {reference.id for reference in self.evidence}
        if len(references) != len(self.evidence):
            raise ValueError('duplicate comparison evidence IDs')
        if missing := _required_refs(self.model_dump(mode='json')) - references:
            raise ValueError(f'unresolved comparison evidence IDs: {", ".join(sorted(missing))}')
        return self

    def to_json_dict(self) -> dict[str, Any]:
        """Return a defensive canonical JSON copy for either output surface."""
        return self.model_dump(mode='json')


class _SharedReader:
    """Coalesce identical reads for the lifetime of one comparison."""

    def __init__(
        self,
        reader: ControllerReadPort,
        clock: AuditClock,
        deadline: float,
        wall_deadline: float,
        selectors: tuple[str, str],
    ) -> None:
        self.reader = reader
        self.clock = clock
        self.deadline = deadline
        self.wall_deadline = wall_deadline
        self.selectors = selectors
        self.site = getattr(reader, 'site', 'default')
        self.tasks: dict[tuple, asyncio.Task[SourcePage]] = {}
        self.calls: dict[tuple, int] = {}

    async def read(self, query: ControllerQuery, deadline: float) -> SourcePage:
        if self.clock.monotonic() >= self.deadline:
            raise TimeoutError('comparison deadline expired before query admission')
        key = (
            query.source_id,
            query.namespace,
            query.path,
            query.method,
            query.parameters,
        )
        self.calls[key] = self.calls.get(key, 0) + 1
        if key not in self.tasks:
            self.tasks[key] = asyncio.create_task(
                self._read_once(query, min(deadline, self.deadline))
            )
        page = await asyncio.shield(self.tasks[key])
        if self.clock.monotonic() >= self.deadline:
            raise TimeoutError('comparison response arrived after its deadline')
        if query.source_id == 'baseline_devices':
            self._validate_pair(page)
        return page

    async def _read_once(self, query: ControllerQuery, deadline: float) -> SourcePage:
        remaining = min(
            deadline - self.clock.monotonic(),
            self.wall_deadline - anyio.current_time(),
        )
        with anyio.fail_after(max(remaining, 0)):
            return await self.reader.read(query, deadline)

    def _validate_pair(self, page: SourcePage) -> None:
        """Validate both identities before either collector can leave baseline capture."""
        if page.status != 'Complete':
            raise ToolError(
                message=page.error or 'Could not obtain an AP inventory',
                error_code=ErrorCodes.CONTROLLER_UNREACHABLE,
            )
        try:
            rows = object_rows(page.payload)
        except ValueError as error:
            raise ToolError(message=str(error), error_code=ErrorCodes.API_ERROR) from error
        site = page.site or str(self.site)
        identities = tuple(select_ap(rows, selector, site) for selector in self.selectors)
        if identities[0].mac == identities[1].mac:
            raise ToolError(
                message='Choose two different access points for a room comparison',
                error_code='INVALID_PARAMETERS',
            )

    def page(self, source_id: str) -> SourcePage | None:
        """Return an already completed page without initiating any work."""
        for key, task in self.tasks.items():
            if key[0] == source_id and task.done() and not task.cancelled():
                if task.exception() is None:
                    return task.result()
        return None

    async def close(self) -> None:
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


class _SharedClock:
    """Coalesce the two collectors' wait for their common follow-up poll."""

    def __init__(self, clock: AuditClock, deadline: float, wall_deadline: float) -> None:
        self.clock = clock
        self.deadline = deadline
        self.wall_deadline = wall_deadline
        self.waits: dict[float, asyncio.Task[None]] = {}

    def utc_now(self):
        return self.clock.utc_now()

    def monotonic(self) -> float:
        return self.clock.monotonic()

    async def sleep_until(self, deadline: float) -> None:
        if deadline not in self.waits:
            self.waits[deadline] = asyncio.create_task(self._sleep_once(deadline))
        await asyncio.shield(self.waits[deadline])

    async def _sleep_once(self, deadline: float) -> None:
        remaining = min(
            self.deadline - self.clock.monotonic(),
            self.wall_deadline - anyio.current_time(),
        )
        with anyio.fail_after(max(remaining, 0)):
            await self.clock.sleep_until(deadline)
        if self.clock.monotonic() >= self.deadline:
            raise TimeoutError('comparison deadline expired during sample wait')

    async def close(self) -> None:
        for task in self.waits.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.waits.values(), return_exceptions=True)


def _owner(page: SourcePage, mac: str | None) -> Mapping[str, Any]:
    """Use only one unambiguous device record from the accepted capture."""
    rows = [row for row in object_rows(page.payload) if mac_or_none(row.get('mac')) == mac]
    return rows[0] if rows and all(row == rows[0] for row in rows) else {}


def _pages(report: APRoomReport, reader: _SharedReader) -> tuple[SourcePage, SourcePage]:
    baseline = reader.page('baseline_devices')
    assert baseline is not None
    latest = reader.page('followup_devices') if report.capture.followup_id else baseline
    return baseline, latest or baseline


def _objects(value: Any) -> tuple[Mapping[str, Any], ...]:
    return (
        tuple(row for row in value if isinstance(row, Mapping))
        if isinstance(value, (tuple, list))
        else ()
    )


def _attachment(
    report: APRoomReport, latest: SourcePage, owner: Mapping[str, Any], policy: AuditPolicy
) -> FrozenJSON:
    uplink = owner.get('uplink')
    uplink = uplink if isinstance(uplink, Mapping) else {}
    switch_mac = mac_or_none(uplink.get('uplink_mac'))
    switch = _owner(latest, switch_mac) if switch_mac else {}
    index = parse_counter(uplink.get('uplink_remote_port'))
    ports = [
        port
        for port in _objects(switch.get('port_table'))
        if parse_counter(port.get('port_idx')) == index
    ]
    known = len(ports) == 1 and index is not None
    occupant = ports[0].get('connected_device_mac') if known else None
    owner_fresh = evaluate_freshness(owner, latest.ended_at, policy)
    switch_fresh = evaluate_freshness(switch, latest.ended_at, policy)
    conflict = occupant is not None and mac_or_none(occupant) != report.target.mac
    valid = known and not conflict and owner_fresh.validity == switch_fresh.validity == 'Valid'
    reason = (
        'attachment_identity_conflict'
        if conflict
        else 'attachment_observation_missing'
        if not known
        else owner_fresh.reason
        if owner_fresh.validity != 'Valid'
        else switch_fresh.reason
        if switch_fresh.validity != 'Valid'
        else 'observed_attachment'
    )
    facts = report.attachment.facts
    autoneg = facts.get('effective_autoneg') if valid else None
    speed = parse_counter(facts.get('negotiated_mbps')) if valid else None
    cap = parse_counter(facts.get('effective_forced_speed_mbps')) if autoneg is False else None
    snapshot = 'followup' if report.capture.followup_id else 'baseline'
    refs = tuple(
        f'{snapshot}:{mac}'
        for mac, row in ((report.target.mac, owner), (switch_mac, switch))
        if mac and row
    )
    if facts.get('effective_autoneg_source') == 'profile':
        refs += (f'profiles:configuration:{report.target.mac}',)
    return FrozenJSON(
        {
            'status': 'Complete'
            if valid and speed and autoneg is not None
            else 'Partial'
            if valid
            else 'Unknown',
            'reason': reason,
            'switch_mac': switch_mac,
            'port_index': index,
            'owner_observed_at': switch_fresh.observed_at.isoformat()
            if switch_fresh.observed_at
            else None,
            'negotiated_mbps': speed if speed else None,
            'configured_cap_mbps': cap if cap else None,
            'autoneg': autoneg,
            'configuration_source': facts.get('effective_autoneg_source', 'unknown'),
            'local_port_max_mbps': facts.get('local_port_max_mbps') if valid else None,
            'evidence_refs': refs,
        }
    )


def _room(report: APRoomReport, reader: _SharedReader, policy: AuditPolicy) -> RoomObservation:
    _, latest = _pages(report, reader)
    owner = _owner(latest, report.target.mac)
    snapshot = 'followup' if report.capture.followup_id else 'baseline'
    refs = (f'{snapshot}:{report.target.mac}',) if owner else ()
    radios = tuple(
        FrozenJSON(
            {
                'radio': row.get('radio'),
                'band': normalize_band(row.get('radio')),
                'channel': row.get('channel'),
                'channel_utilisation_percent': row.get('cu_total'),
                'station_count': row.get('num_sta'),
                'transmit_power': row.get('tx_power'),
                'evidence_refs': refs,
            }
        )
        for row in report.sampling.current_radios
    )
    bands = tuple(
        sorted(
            {
                band
                for row in (*radios, *_objects(owner.get('vap_table')))
                if isinstance(row, Mapping)
                and (band := normalize_band(row.get('band')) or normalize_band(row.get('radio')))
            }
        )
    )
    client_source = next((row for row in report.sources if row.id == 'clients'), None)
    return RoomObservation(
        target=report.target,
        captured_at=latest.ended_at,
        freshness=evaluate_freshness(owner, latest.ended_at, policy),
        bands=bands,
        radios=radios,
        current_clients=len(report.clients.current_on_target)
        if client_source and client_source.status in ('Complete', 'Partial')
        else None,
        clients_status=client_source.status if client_source else 'Unknown',
        current_clients_is_lower_bound=bool(
            not client_source
            or client_source.status != 'Complete'
            or any(
                reason.startswith(('client_observation_', 'invalid_client_'))
                for reason in report.clients.reasons
            )
        ),
        client_evidence_refs=(f'clients:count:{report.target.mac}',)
        if client_source
        and client_source.status in ('Complete', 'Partial')
        and reader.page('clients') is not None
        else (),
        attachment=_attachment(report, latest, owner, policy),
        sampling_status=report.sampling.status,
        sampling_reasons=report.sampling.reasons,
        execution=report.execution,
        upstream_truncation=report.truncation,
        evidence_refs=refs,
    )


def _window(metric: Measurement, report: APRoomReport, reader: _SharedReader):
    before, after = _pages(report, reader)
    start = observation_time(_owner(before, metric.subject.owner_mac).get('last_seen'))
    end = observation_time(_owner(after, metric.subject.owner_mac).get('last_seen'))
    if start is None or end is None or before is after:
        return None
    return ObservationWindow(started_at=start, ended_at=end)


def _metrics(
    left: APRoomReport, right: APRoomReport, reader: _SharedReader
) -> tuple[ComparedMetric, ...]:
    def index(report: APRoomReport) -> dict[tuple, list[Measurement]]:
        values: dict[tuple, list[Measurement]] = {}
        for metric in report.sampling.metrics:
            if metric.name not in (
                'retry_attempt_ratio_percent',
                'aggregate_retry_attempt_ratio_percent',
                'rx_bits_per_second',
                'tx_bits_per_second',
                'rx_errors_per_second',
            ):
                continue
            key = (metric.name, metric.subject.kind, metric.subject.band, metric.subject.id)
            values.setdefault(key, []).append(metric)
        return values

    left_rows, right_rows = index(left), index(right)
    result = []
    for key in sorted(left_rows.keys() | right_rows.keys(), key=str):
        first, second = left_rows.get(key, []), right_rows.get(key, [])
        ambiguous = len(first) > 1 or len(second) > 1
        pairs = (
            [(metric, None) for metric in first] + [(None, metric) for metric in second]
            if ambiguous
            else [(first[0] if first else None, second[0] if second else None)]
        )
        for a, b in pairs:
            a_window = _window(a, left, reader) if a else None
            b_window = _window(b, right, reader) if b else None
            reason = (
                'ambiguous_vap_pairing'
                if ambiguous
                else 'metric_missing_on_one_ap'
                if a is None or b is None
                else 'invalid_measurement'
                if a.validity != 'Valid' or b.validity != 'Valid'
                else 'partial_aggregate_coverage'
                if key[0] == 'aggregate_retry_attempt_ratio_percent'
                and (left.sampling.partial_coverage or right.sampling.partial_coverage)
                else 'units_differ'
                if a.unit != b.unit
                else 'owner_windows_differ'
                if a_window != b_window or a_window is None
                else 'compatible_observations'
            )
            delta = None
            if reason == 'compatible_observations':
                assert a is not None and b is not None
                assert a.value is not None and b.value is not None
                delta = b.value - a.value
            result.append(
                ComparedMetric(
                    name=key[0],
                    scope=key[1],
                    band=key[2],
                    wlan_id=key[3],
                    left=a,
                    right=b,
                    left_window=a_window,
                    right_window=b_window,
                    delta_right_minus_left=delta,
                    delta_unit='percentage points'
                    if a and a.unit == 'percent'
                    else (a.unit if a else b.unit if b else None),
                    reason=reason,
                )
            )
    return tuple(result)


def _compose(
    left: APRoomReport, right: APRoomReport, reader: _SharedReader, policy: AuditPolicy
) -> RoomComparisonReport:
    baseline, _ = _pages(left, reader)
    followup = reader.page('followup_devices')
    capture = left.capture.model_dump()
    shared_followup = bool(left.capture.followup_id and right.capture.followup_id)
    capture.update(
        followup_id='followup' if shared_followup else None,
        accepted_device_snapshots=min(
            left.capture.accepted_device_snapshots, right.capture.accepted_device_snapshots
        ),
        baseline_received_at=baseline.ended_at,
        followup_received_at=followup.ended_at if followup and shared_followup else None,
        shared_source_ids=tuple(
            sorted({key[0] for key, count in reader.calls.items() if count > 1})
        ),
    )
    source_ids = sorted({source.id for report in (left, right) for source in report.sources})
    observations = (_room(left, reader, policy), _room(right, reader, policy))
    metrics = _metrics(left, right, reader)
    wanted = {ref for room in observations for ref in room.evidence_refs}
    wanted.update(
        ref
        for room in observations
        for ref in (*room.client_evidence_refs, *room.attachment.get('evidence_refs', ()))
    )
    wanted.update(
        ref
        for row in metrics
        for metric in (row.left, row.right)
        if metric
        for ref in metric.evidence_refs
    )
    evidence = {ref.id: ref for report in (left, right) for ref in report.evidence}
    for room in observations:
        for ref_id in (*room.evidence_refs, *room.attachment.get('evidence_refs', ())):
            if ref_id in evidence:
                continue
            prefix, mac = ref_id.split(':', 1)
            page = (
                reader.page(f'{prefix}_devices')
                if prefix in ('baseline', 'followup')
                else (reader.page(prefix))
            )
            if page is not None:
                evidence[ref_id] = EvidenceRef(
                    id=ref_id,
                    source_id=page.source_id,
                    subject=Subject(kind='device', owner_mac=mac, site=room.target.site)
                    if prefix in ('baseline', 'followup')
                    else Subject(
                        kind='port_configuration',
                        owner_mac=room.target.mac,
                        site=room.target.site,
                    ),
                    field_path='data',
                    observed_at=page.ended_at,
                )
        for ref_id in room.client_evidence_refs:
            page = reader.page('clients')
            if page is not None:
                evidence[ref_id] = EvidenceRef(
                    id=ref_id,
                    source_id='clients',
                    subject=Subject(
                        kind='ap_clients', owner_mac=room.target.mac, site=room.target.site
                    ),
                    field_path='data[].{mac,ap_mac,is_wired,is_online,last_seen}',
                    observed_at=page.ended_at,
                    quality='derived',
                )
    return _finalize(
        RoomComparisonReport(
            execution='deadline'
            if 'deadline' in (left.execution, right.execution)
            else 'finished',
            left=observations[0],
            right=observations[1],
            capture=SharedCapture(**capture),
            metrics=metrics,
            sources=tuple(
                ComparedSource(
                    id=source_id,
                    left=next((row for row in left.sources if row.id == source_id), None),
                    right=next((row for row in right.sources if row.id == source_id), None),
                )
                for source_id in source_ids
            ),
            evidence=tuple(evidence[ref] for ref in sorted(wanted) if ref in evidence),
            sanitised_paths=tuple(sorted(set(left.sanitised_paths) | set(right.sanitised_paths))),
        ),
        policy,
    )


def _required_refs(value: Any) -> set[str]:
    """Find every nested compact fact's proof IDs."""
    result: set[str] = set()
    if isinstance(value, dict):
        result.update(value.get('evidence_refs', ()))
        result.update(value.get('client_evidence_refs', ()))
        for child in value.values():
            result.update(_required_refs(child))
    elif isinstance(value, list):
        for child in value:
            result.update(_required_refs(child))
    return result


def _encoded_size(value: dict[str, Any]) -> int:
    return len(
        json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    )


def _finalize(report: RoomComparisonReport, policy: AuditPolicy) -> RoomComparisonReport:
    """Bound optional comparison detail while retaining identities and proof closure."""
    data = report.to_json_dict()
    limit = min(policy.max_output_bytes, 64 * 1024)
    truncation = data['truncation']
    truncation.update(text_limit=policy.text_limit, output_byte_limit=limit)

    def trim(value: Any, field: str = '') -> Any:
        if isinstance(value, dict):
            return {key: trim(child, key) for key, child in value.items()}
        if isinstance(value, list):
            return [trim(child, field) for child in value]
        if (
            isinstance(value, str)
            and len(value) > policy.text_limit
            and field
            not in {
                'id',
                'source_id',
                'owner_mac',
                'mac',
                'site',
                'bssid',
                'evidence_refs',
                'client_evidence_refs',
                'field_path',
            }
        ):
            truncation['text_omitted'] += len(value) - policy.text_limit
            return value[: policy.text_limit]
        return value

    data = {key: trim(value) if key != 'truncation' else value for key, value in data.items()}
    data['truncation'] = truncation
    while True:
        required = _required_refs(data)
        data['evidence'] = [ref for ref in data['evidence'] if ref['id'] in required]
        for _ in range(8):
            size = _encoded_size(data)
            if size == truncation['encoded_bytes']:
                break
            truncation['encoded_bytes'] = size
        if _encoded_size(data) <= limit:
            return RoomComparisonReport.model_validate(data)
        if data['metrics']:
            data['metrics'].pop()
        else:
            side = max(('left', 'right'), key=lambda key: len(data[key]['radios']))
            if not data[side]['radios']:
                raise ToolError(
                    message='Mandatory room comparison summary exceeds the report byte budget',
                    error_code='RESULT_TOO_LARGE',
                )
            data[side]['radios'].pop()
        truncation['rows_omitted'] += 1


def render_comparison(report: RoomComparisonReport, *, markdown: bool = False) -> str:
    """Render the compact report through the bounded presentation module."""
    from .comparison_render import render_comparison as render

    return render(report, markdown=markdown)


class RoomComparator:
    """Audit two actual APs with one request-scoped controller read cache."""

    def __init__(
        self,
        reader: ControllerReadPort | None = None,
        clock: AuditClock | None = None,
        policy: AuditPolicy | None = None,
    ) -> None:
        """Accept the same I/O and scheduling boundaries as an AP audit."""
        self.clock = clock or SystemAuditClock()
        self.policy = policy or AuditPolicy()
        self.reader = reader or GuardedControllerReader(
            self.clock, self.policy.request_timeout_seconds
        )

    async def compare(
        self,
        ap: str,
        reference_ap: str,
        history_hours: int = 24,
        sample_seconds: int = 0,
    ) -> RoomComparisonReport:
        """Compare exact AP selectors without changing controller state."""
        try:
            requests = tuple(
                AuditRequest(
                    ap=selector,
                    history_hours=history_hours,
                    sample_seconds=sample_seconds,
                )
                for selector in (ap, reference_ap)
            )
        except ValidationError as error:
            message = '; '.join(item['msg'] for item in error.errors(include_input=False))
            raise ToolError(message=message, error_code='INVALID_PARAMETERS') from None
        budget = min(
            self.policy.budget_seconds(requests[0]),
            anyio.current_effective_deadline() - anyio.current_time(),
        )
        allowance = budget - self.policy.finalization_seconds
        if allowance <= 0 or (sample_seconds and allowance < sample_seconds + 15):
            raise ToolError(
                message='The available deadline cannot fit the requested comparison',
                error_code=ErrorCodes.TIMEOUT,
            )
        deadline = self.clock.monotonic() + allowance
        wall_deadline = anyio.current_time() + allowance
        reader = _SharedReader(
            self.reader, self.clock, deadline, wall_deadline, (ap, reference_ap)
        )
        clock = _SharedClock(self.clock, deadline, wall_deadline)
        tasks: list[asyncio.Task] = []
        try:
            policy = self.policy.model_copy(update={'max_budget_seconds': budget})
            tasks = [
                asyncio.create_task(
                    APRoomAuditor(reader=reader, clock=clock, policy=policy).run(request)
                )
                for request in requests
            ]
            reports = await asyncio.gather(*tasks)
            left, right = reports
            return _compose(left, right, reader, self.policy)
        except ReadOnlyViolation as error:
            raise ToolError(
                message='An attempted controller write was refused',
                error_code=ErrorCodes.READ_ONLY_VIOLATION,
            ) from error
        finally:
            with anyio.CancelScope(shield=True):
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await reader.close()
                await clock.close()


def default_comparator() -> RoomComparator:
    """Construct the production comparison facade without performing I/O."""
    return RoomComparator()


async def compare_ap_rooms(
    ap: str,
    reference_ap: str,
    history_hours: int = 24,
    sample_seconds: int = 0,
) -> RoomComparisonReport:
    """Compare two actual APs using shared snapshot and optional interval reads."""
    return await default_comparator().compare(
        ap, reference_ap, history_hours=history_hours, sample_seconds=sample_seconds
    )
