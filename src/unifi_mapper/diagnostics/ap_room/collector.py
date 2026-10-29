"""Sequential, budgeted evidence collection for one pinned access point."""

import ipaddress
import math
import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.diagnostics.ap_room.evidence import (
    AuditEvidence,
    Capture,
    ClientObservation,
    ControllerQuery,
    DeviceSnapshot,
    EvidenceRef,
    FrozenJSON,
    SourcePage,
    SourceSummary,
    Subject,
    TargetIdentity,
)
from unifi_mapper.diagnostics.ap_room.history import (
    HistoryReader,
    HistoryResult,
    mac_or_none,
    object_rows,
    text_or_none,
    timestamp_or_none,
)
from unifi_mapper.diagnostics.ap_room.ports import AuditClock, ControllerReadPort
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, AuditRequest, normalized_mac


def select_ap(rows: tuple[Mapping[str, Any], ...], selector: str, site: str) -> TargetIdentity:
    """Resolve exact name, MAC or IP and pin site/MAC identity."""
    selector = selector.strip()
    try:
        wanted, field = normalized_mac(selector), 'mac'
    except ValueError:
        try:
            wanted, field = str(ipaddress.ip_address(selector)), 'ip'
        except ValueError:
            wanted, field = selector.casefold(), 'name'
    matches: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        value = str(row.get(field, ''))
        if field == 'mac':
            try:
                value = normalized_mac(value)
            except ValueError:
                continue
        elif field == 'name':
            value = value.casefold()
        elif field == 'ip':
            try:
                value = str(ipaddress.ip_address(value))
            except ValueError:
                continue
        if value != wanted:
            continue
        try:
            mac = normalized_mac(str(row.get('mac', '')))
        except ValueError:
            raise ToolError(
                message='Matched AP has no valid MAC identity', error_code=ErrorCodes.API_ERROR
            ) from None
        if mac in matches and dict(matches[mac]) != dict(row):
            raise ToolError(
                message='Conflicting records for the target MAC', error_code='INVALID_PARAMETERS'
            )
        matches[mac] = row
    if len(matches) > 1:
        raise ToolError(
            message='The exact selector matches several devices; use an exact MAC',
            error_code='INVALID_PARAMETERS',
        )
    if not matches:
        raise ToolError(
            message='No adopted AP matches that exact selector',
            error_code=ErrorCodes.DEVICE_NOT_FOUND,
        )
    mac, row = next(iter(matches.items()))
    if any(
        mac_or_none(candidate.get('mac')) == mac and dict(candidate) != dict(row)
        for candidate in rows
    ):
        raise ToolError(
            message='Conflicting records for the target MAC', error_code='INVALID_PARAMETERS'
        )
    if row.get('type') not in ('uap', 'ap') or row.get('adopted') is False:
        raise ToolError(
            message='The selected device is not an access point',
            error_code=ErrorCodes.DEVICE_NOT_FOUND,
        )
    return TargetIdentity(
        site=site, mac=mac, name=row.get('name'), model=row.get('model'), state=row.get('state')
    )


class AuditCollector:
    """Own all network ordering and publish only independently owned evidence."""

    def __init__(
        self, reader: ControllerReadPort, clock: AuditClock, policy: AuditPolicy | None = None
    ) -> None:
        """Keep dependencies and per-run accepted evidence explicit."""
        self.reader, self.clock, self.policy = reader, clock, policy or AuditPolicy()
        self.accepted: AuditEvidence | None = None
        self.queries = 0
        self.followup_due: float | None = None

    async def collect(self, request: AuditRequest, deadline: float) -> AuditEvidence:
        """Capture and resolve the baseline; optional collection extends this same flow."""
        self.accepted = None
        self.queries = 1
        self.followup_due = None
        if self.clock.monotonic() >= deadline:
            raise TimeoutError('audit deadline expired before baseline admission')
        page = await self.reader.read(
            ControllerQuery(source_id='baseline_devices', path='stat/device'), deadline
        )
        if self.clock.monotonic() >= deadline:
            raise TimeoutError('baseline arrived after the audit deadline')
        if page.status != 'Complete':
            raise ToolError(
                message=page.error or 'Could not obtain an AP inventory',
                error_code=ErrorCodes.CONTROLLER_UNREACHABLE,
            )
        try:
            rows = object_rows(page.payload)
        except ValueError as error:
            raise ToolError(message=str(error), error_code=ErrorCodes.API_ERROR) from error
        site = page.site or str(getattr(self.reader, 'site', 'default'))
        target = select_ap(rows, request.ap, site)
        raw_count = len(rows)
        rows = distinct_rows(rows)
        snapshot = DeviceSnapshot(
            id='baseline',
            site=site,
            requested_at=page.started_at,
            received_at=page.ended_at,
            requested_monotonic=page.started_monotonic,
            received_monotonic=page.ended_monotonic,
            devices=tuple(FrozenJSON(row) for row in rows),
            source_id=page.source_id,
        )
        refs = tuple(
            EvidenceRef(
                id=f'baseline:{mac}',
                source_id=page.source_id,
                subject=Subject(kind='device', owner_mac=mac, site=site),
                observed_at=page.ended_at,
            )
            for mac in device_macs(rows)
        )
        self.accepted = AuditEvidence(
            request=request,
            target=target,
            snapshots=(snapshot,),
            capture=Capture(
                baseline_id='baseline',
                started_device_snapshots=1,
                accepted_device_snapshots=1,
                received_at=page.ended_at,
            ),
            sources=(
                SourceSummary(
                    id=page.source_id,
                    kind=page.kind,
                    path=page.path,
                    status='Complete',
                    http_status=page.http_status,
                    started_at=page.started_at,
                    ended_at=page.ended_at,
                    pages=1,
                    records=raw_count,
                    unique=len(rows),
                    examined=raw_count,
                    retained=len(rows),
                    stop_reason='exhausted',
                ),
            ),
            evidence=refs,
            sanitised_paths=page.sanitised_paths,
            records=FrozenJSON({'baseline_devices': rows}),
        )
        self._inventory_facts(rows, 'baseline')
        if request.sample_seconds:
            self.followup_due = page.ended_monotonic + request.sample_seconds
            self._update(
                capture=self.accepted.capture.model_copy(
                    update={
                        'due_at': page.ended_at + timedelta(seconds=request.sample_seconds),
                    }
                )
            )
            if (
                self.followup_due + self.policy.request_timeout_seconds > deadline
                or self.queries >= self.policy.max_queries
            ):
                self._summary(
                    SourceSummary(
                        id='followup_devices',
                        kind='legacy',
                        path='stat/device',
                        status='Unknown',
                        stop_reason='insufficient_budget',
                    )
                )
                self.followup_due = None
        for source_id, path, namespace in STATIC_SOURCES:
            await self._prioritize_followup(deadline)
            await self._static_read(
                ControllerQuery(
                    source_id=source_id,
                    path=path,
                    namespace=namespace,
                ),
                deadline,
            )
        if request.compare_model or (
            request.installation and request.installation.lan_destination
        ):
            await self._integration(deadline)
        await self._prioritize_followup(deadline, force=True)
        history = HistoryReader(
            self._read,
            self.policy,
            target.site,
            target.mac,
            tuple(mac for row in rows if (mac := mac_or_none(row.get('mac')))),
            tuple(
                dict.fromkeys(
                    (*request.include_clients, *(client.mac for client in self.accepted.clients))
                )
            ),
        )
        await history.collect(
            self.accepted.snapshots[-1].received_at,
            request.history_hours,
            deadline,
            self._publish_history,
        )
        return self.accepted

    def _publish_history(self, history: HistoryResult) -> None:
        assert self.accepted is not None
        source_ids = {source.id for source in history.sources}
        records = self.accepted.records.to_dict()
        records.update(history.records.to_dict())
        self._update(
            records=FrozenJSON(records),
            associations=history.associations,
            changes=history.changes,
            sources=tuple(
                source for source in self.accepted.sources if source.id not in source_ids
            )
            + history.sources,
            evidence=tuple(
                ref for ref in self.accepted.evidence if ref.source_id not in source_ids
            )
            + history.evidence,
        )

    async def _prioritize_followup(self, deadline: float, *, force: bool = False) -> None:
        due = self.followup_due
        if due is None:
            return
        if not force and self.clock.monotonic() + self.policy.request_timeout_seconds <= due:
            return
        self.followup_due = None
        assert self.accepted is not None
        if self.clock.monotonic() < due:
            await self.clock.sleep_until(due)
        if self.clock.monotonic() >= deadline:
            self._summary(
                SourceSummary(
                    id='followup_devices',
                    kind='legacy',
                    path='stat/device',
                    status='Unknown',
                    stop_reason='deadline',
                )
            )
            raise TimeoutError('audit deadline expired while awaiting follow-up')
        self._update(
            capture=self.accepted.capture.model_copy(
                update={
                    'started_device_snapshots': 2,
                    'started_at': self.clock.utc_now(),
                    'scheduling_delay_seconds': max(0.0, self.clock.monotonic() - due),
                }
            )
        )
        page = await self._read(
            ControllerQuery(
                source_id='followup_devices',
                path='stat/device',
            ),
            deadline,
        )
        if page is None:
            return
        rows: tuple[Mapping[str, Any], ...] = ()
        reason = page.error
        status = page.status
        if status == 'Complete':
            try:
                rows = object_rows(page.payload)
            except ValueError as error:
                status, reason = 'Unknown', str(error)
        raw_count = len(rows)
        rows = distinct_rows(rows)
        self._summary(
            SourceSummary(
                id=page.source_id,
                kind=page.kind,
                path=page.path or 'stat/device',
                status=status,
                http_status=page.http_status,
                started_at=page.started_at,
                ended_at=page.ended_at,
                pages=1,
                records=raw_count,
                unique=len(rows),
                stop_reason='exhausted' if status == 'Complete' else 'source_failure',
                reasons=(reason,) if reason else (),
            )
        )
        if status != 'Complete':
            return
        snapshot = DeviceSnapshot(
            id='followup',
            site=self.accepted.target.site,
            requested_at=page.started_at,
            received_at=page.ended_at,
            requested_monotonic=page.started_monotonic,
            received_monotonic=page.ended_monotonic,
            devices=tuple(FrozenJSON(row) for row in rows),
            source_id=page.source_id,
            sanitised_paths=page.sanitised_paths,
        )
        refs = tuple(
            EvidenceRef(
                id=f'followup:{mac}',
                source_id=page.source_id,
                subject=Subject(kind='device', owner_mac=mac, site=self.accepted.target.site),
                observed_at=page.ended_at,
            )
            for mac in device_macs(rows)
        )
        records = self.accepted.records.to_dict()
        records['followup_devices'] = rows
        self._update(
            snapshots=(*self.accepted.snapshots, snapshot),
            records=FrozenJSON(records),
            evidence=(*self.accepted.evidence, *refs),
            capture=self.accepted.capture.model_copy(
                update={
                    'followup_id': 'followup',
                    'accepted_device_snapshots': 2,
                    'started_at': page.started_at,
                    'received_at': page.ended_at,
                    'scheduling_delay_seconds': max(0.0, page.started_monotonic - due),
                }
            ),
        )
        self._inventory_facts(rows, 'followup')

    def _inventory_facts(self, rows: tuple[Mapping[str, Any], ...], capture: str) -> None:
        ports: list[FrozenJSON] = []
        attachments: list[FrozenJSON] = []
        power: list[FrozenJSON] = []
        for row in rows:
            mac = mac_or_none(row.get('mac'))
            if mac is None:
                continue
            provenance = {'owner_mac': mac, 'evidence_refs': (f'{capture}:{mac}',)}
            table = row.get('port_table', ())
            if isinstance(table, (list, tuple)):
                for port in table:
                    if isinstance(port, Mapping):
                        fact = FrozenJSON({**port, **provenance})
                        ports.append(fact)
                        if any(key.startswith('poe_') for key in port):
                            power.append(fact)
            uplink = row.get('uplink')
            if isinstance(uplink, Mapping):
                attachments.append(FrozenJSON({**uplink, **provenance}))
        self._update(ports=tuple(ports), power=tuple(power), attachments=tuple(attachments))

    def _update(self, **values: Any) -> None:
        """Publish a new frozen value; previously accepted values never change."""
        assert self.accepted is not None
        self.accepted = self.accepted.model_copy(update=values)

    def _summary(self, summary: SourceSummary) -> None:
        assert self.accepted is not None
        sources = tuple(item for item in self.accepted.sources if item.id != summary.id)
        self._update(sources=(*sources, summary))

    async def _read(self, query: ControllerQuery, deadline: float) -> SourcePage | None:
        await self._prioritize_followup(deadline)
        if self.clock.monotonic() >= deadline:
            self._summary(
                SourceSummary(
                    id=query.source_id,
                    kind=query.namespace,
                    path=query.path,
                    status='Unknown',
                    stop_reason='deadline',
                )
            )
            raise TimeoutError('audit deadline expired before query admission')
        reserved = int(self.followup_due is not None)
        if self.queries >= self.policy.max_queries - reserved:
            self._summary(
                SourceSummary(
                    id=query.source_id,
                    kind=query.namespace,
                    path=query.path,
                    status='Unknown',
                    stop_reason='query_limit',
                    limits=FrozenJSON({'max_queries': self.policy.max_queries}),
                )
            )
            return None
        self.queries += 1
        try:
            page = await self.reader.read(query, deadline)
            if self.clock.monotonic() >= deadline:
                raise TimeoutError('audit response arrived after its deadline')
        except TimeoutError:
            self._summary(
                SourceSummary(
                    id=query.source_id,
                    kind=query.namespace,
                    path=query.path,
                    status='Unknown',
                    stop_reason='deadline',
                )
            )
            raise
        assert self.accepted is not None
        self._update(
            sanitised_paths=tuple(
                sorted(set(self.accepted.sanitised_paths) | set(page.sanitised_paths))
            )
        )
        if page.site is not None and page.site != self.accepted.target.site:
            return page.model_copy(
                update={
                    'status': 'Unknown',
                    'error': 'source_site_mismatch',
                    'payload': FrozenJSON(),
                }
            )
        return page

    async def _object_read(
        self, source_id: str, path: str, deadline: float
    ) -> Mapping[str, Any] | None:
        query = ControllerQuery(source_id=source_id, path=path, namespace='integration')
        page = await self._read(query, deadline)
        if page is None:
            return None
        payload = page.payload.get('data', page.payload)
        valid = isinstance(payload, Mapping) and bool(payload)
        identity_mismatch = False
        if isinstance(payload, Mapping) and source_id.startswith('integration_device:'):
            identity_mismatch = (
                mac_or_none(payload.get('macAddress')) != source_id.split(':', 1)[1]
            )
            valid = valid and not identity_mismatch
        status = 'Complete' if valid and page.status == 'Complete' else 'Unknown'
        self._summary(
            SourceSummary(
                id=source_id,
                kind='integration',
                path=path,
                status=status,
                http_status=page.http_status,
                started_at=page.started_at,
                ended_at=page.ended_at,
                pages=1,
                records=int(status == 'Complete'),
                stop_reason='identity_mismatch'
                if identity_mismatch
                else 'exhausted'
                if status == 'Complete'
                else 'source_failure'
                if page.status != 'Complete'
                else 'malformed_envelope',
                reasons=(page.error,) if page.error else (),
            )
        )
        if status != 'Complete' or not isinstance(payload, Mapping):
            return None
        assert self.accepted is not None
        records = self.accepted.records.to_dict()
        records[source_id] = payload
        self._update(
            records=FrozenJSON(records),
            evidence=(
                *self.accepted.evidence,
                EvidenceRef(
                    id=f'{source_id}:object',
                    source_id=source_id,
                    subject=Subject(kind='integration', site=self.accepted.target.site),
                    observed_at=page.ended_at,
                ),
            ),
        )
        return payload

    async def _integration(self, deadline: float) -> None:
        """Resolve only attachment/destination devices through documented read endpoints."""
        assert self.accepted is not None
        info = await self._object_read('integration_info', 'v1/info', deadline)
        if info is None:
            return
        controller = self.accepted.controller.to_dict()
        version = text_or_none(info.get('applicationVersion'))
        previous = controller.get('network_version')
        controller.update(
            {
                'applicationVersion': version,
                'network_version': None
                if previous and version and previous != version
                else version or previous,
            }
        )
        self._update(controller=FrozenJSON(controller))
        await self._static_read(
            ControllerQuery(
                source_id='integration_sites',
                path='v1/sites',
                namespace='integration',
            ),
            deadline,
        )
        sites = self.accepted.records.get('integration_sites', ())
        matching = tuple(
            row for row in sites if row.get('internalReference') == self.accepted.target.site
        )
        site_id = matching[0].get('id') if len(matching) == 1 else None
        if not isinstance(site_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', site_id):
            self._summary(
                SourceSummary(
                    id='integration_devices',
                    kind='integration',
                    path='v1/sites',
                    status='Unknown',
                    stop_reason='site_unresolved',
                )
            )
            return
        wanted = self._attachment_macs()
        found: dict[str, str] = {}
        listing: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        path = f'v1/sites/{site_id}/devices'
        summary = SourceSummary(
            id='integration_devices',
            kind='integration',
            path=path,
            status='Unknown',
            limits=FrozenJSON({'max_pages': self.policy.max_history_pages}),
        )
        for page_index in range(self.policy.max_history_pages):
            page = await self._read(
                ControllerQuery(
                    source_id='integration_devices',
                    path=path,
                    namespace='integration',
                    parameters=FrozenJSON(
                        {
                            'offset': page_index * self.policy.history_page_size,
                            'limit': self.policy.history_page_size,
                        }
                    ),
                ),
                deadline,
            )
            if page is None:
                break
            reason = page.error
            rows: tuple[Mapping[str, Any], ...] = ()
            if page.status == 'Complete':
                try:
                    rows = object_rows(page.payload)
                except ValueError as error:
                    reason = str(error)
            if page.status != 'Complete' or reason:
                summary = summary.model_copy(
                    update={
                        'status': 'Partial' if listing else 'Unknown',
                        'http_status': page.http_status,
                        'stop_reason': 'source_failure'
                        if page.status != 'Complete'
                        else 'malformed_envelope',
                        'reasons': (reason,) if reason else (),
                    }
                )
                self._summary(summary)
                break
            new = 0
            for row in rows:
                mac = mac_or_none(row.get('macAddress'))
                device_id = row.get('id')
                if mac is None or mac in seen:
                    continue
                seen.add(mac)
                new += 1
                listing.append(row)
                if (
                    mac in wanted
                    and isinstance(device_id, str)
                    and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', device_id)
                ):
                    found[mac] = device_id
            complete = len(rows) < self.policy.history_page_size or set(found) == set(wanted)
            reason = 'requested_devices_found' if set(found) == set(wanted) else 'exhausted'
            if not complete:
                reason = 'repeated_page' if not new else 'page_limit'
            summary = summary.model_copy(
                update={
                    'status': 'Complete' if complete else 'Partial',
                    'http_status': page.http_status,
                    'started_at': summary.started_at or page.started_at,
                    'ended_at': page.ended_at,
                    'pages': page_index + 1,
                    'records': summary.records + len(rows),
                    'unique': len(listing),
                    'examined': summary.examined + len(rows),
                    'retained': len(listing),
                    'stop_reason': reason,
                }
            )
            self._summary(summary)
            records = self.accepted.records.to_dict()
            records['integration_devices'] = listing
            self._update(records=FrozenJSON(records))
            if complete or not new:
                break
        for mac in sorted(found):
            await self._object_read(
                f'integration_device:{mac}',
                f'{path}/{found[mac]}',
                deadline,
            )

    def _attachment_macs(self) -> tuple[str, ...]:
        """Bound candidate attachment and optional destination paths with visited identities."""
        assert self.accepted is not None
        inventory = {
            mac: row
            for row in self.accepted.snapshots[-1].devices
            if (mac := mac_or_none(row.get('mac')))
        }
        roots = [self.accepted.target.mac]
        intent = self.accepted.request.installation
        if intent and intent.lan_destination:
            roots.append(intent.lan_destination)
        wanted: set[str] = set()
        for root in roots:
            current: str | None = root
            for _ in range(self.policy.max_topology_hops):
                if current is None or current in wanted:
                    break
                wanted.add(current)
                uplink = inventory.get(current, {}).get('uplink')
                current = (
                    mac_or_none(uplink.get('uplink_mac'))
                    if (isinstance(uplink, Mapping))
                    else None
                )
        return tuple(sorted(wanted))

    async def _static_read(self, query: ControllerQuery, deadline: float) -> None:
        page = await self._read(query, deadline)
        if page is None:
            return
        reason = page.error
        records: tuple[Mapping[str, Any], ...] = ()
        status = page.status
        if status == 'Complete':
            try:
                records = object_rows(page.payload)
            except ValueError as error:
                status, reason = 'Unknown', str(error)
        self._summary(
            SourceSummary(
                id=query.source_id,
                kind=query.namespace,
                path=page.path or query.path,
                status=status,
                http_status=page.http_status,
                started_at=page.started_at,
                ended_at=page.ended_at,
                pages=1,
                records=len(records),
                examined=len(records),
                unique=len(records),
                retained=len(records),
                stop_reason='exhausted'
                if status == 'Complete'
                else 'malformed_envelope'
                if page.status == 'Complete'
                else 'source_failure',
                reasons=(reason,) if reason else (),
            )
        )
        if status != 'Complete':
            return
        assert self.accepted is not None
        values = self.accepted.records.to_dict()
        values[query.source_id] = records
        refs = tuple(
            EvidenceRef(
                id=f'{query.source_id}:{row.get("_id", index)}',
                source_id=query.source_id,
                subject=Subject(kind=query.source_id, site=self.accepted.target.site),
                observed_at=page.ended_at,
            )
            for index, row in enumerate(records)
        )
        updates: dict[str, Any] = {'records': FrozenJSON(values)}
        if query.source_id == 'clients':
            observations = self._clients(records, page)
            clients = observations[: self.policy.max_clients]
            updates['clients'] = clients
            values[query.source_id] = tuple(client.raw for client in clients)
            updates['records'] = FrozenJSON(values)
            current_summary = next(
                item for item in self.accepted.sources if item.id == query.source_id
            )
            reasons = tuple(
                reason
                for applies, reason in (
                    (len(observations) > len(clients), 'client_limit'),
                    (
                        any(client.raw.get('observation_conflict') for client in observations),
                        'client_observation_conflict',
                    ),
                    (
                        any(mac_or_none(row.get('mac')) is None for row in records),
                        'invalid_client_identity',
                    ),
                )
                if applies
            )
            self._summary(
                current_summary.model_copy(
                    update={
                        'status': 'Partial' if reasons else 'Complete',
                        'unique': len(observations),
                        'retained': len(clients),
                        'reasons': reasons,
                        'limits': FrozenJSON({'max_clients': self.policy.max_clients}),
                    }
                )
            )
            refs = tuple(
                EvidenceRef(
                    id=f'clients:{client.mac}',
                    source_id=query.source_id,
                    subject=Subject(
                        kind='client', owner_mac=client.mac, site=self.accepted.target.site
                    ),
                    observed_at=client.observed_at,
                )
                for client in clients
            )
        elif query.source_id in ('wlans', 'profiles', 'networks', 'ap_groups'):
            updates[query.source_id] = tuple(FrozenJSON(row) for row in records)
        elif query.source_id == 'sysinfo':
            versions = {str(row['version']) for row in records if row.get('version')}
            updates['controller'] = FrozenJSON(
                {
                    'network_version': next(iter(versions)) if len(versions) == 1 else None,
                    'sysinfo': records,
                }
            )
        elif query.source_id == 'health':
            updates['wan'] = FrozenJSON({'health': records})
        updates['evidence'] = (*self.accepted.evidence, *refs)
        self._update(**updates)

    def _clients(
        self, records: tuple[Mapping[str, Any], ...], page: SourcePage
    ) -> tuple[ClientObservation, ...]:
        assert self.accepted is not None
        grouped: dict[str, list[ClientObservation]] = {}
        target = self.accepted.target.mac
        included = self.accepted.request.include_clients
        for row in distinct_rows(records):
            mac = mac_or_none(row.get('mac'))
            if mac is None:
                continue
            grouped.setdefault(mac, []).append(
                ClientObservation(
                    site=self.accepted.target.site,
                    mac=mac,
                    name=text_or_none(
                        row.get('name') or row.get('hostname'), self.policy.text_limit
                    ),
                    wired=bool_or_none(row.get('is_wired')),
                    active=bool_or_none(row.get('is_online', True)),
                    ap_mac=mac_or_none(row.get('ap_mac')),
                    band=text_or_none(row.get('radio') or row.get('radio_band')),
                    protocol=text_or_none(
                        row.get('radio_proto') or row.get('proto') or row.get('protocol')
                    ),
                    mlo=bool_or_none(row.get('mlo', row.get('is_mlo'))),
                    signal=number_or_none(row.get('signal')),
                    tx_rate=number_or_none(row.get('tx_rate')),
                    rx_rate=number_or_none(row.get('rx_rate')),
                    observed_at=timestamp_or_none(row.get('last_seen')),
                    source_id=page.source_id,
                    evidence_refs=(f'clients:{mac}',),
                    raw=FrozenJSON(row),
                )
            )
        return tuple(
            sorted(
                (_merge_client_observations(rows) for rows in grouped.values()),
                key=lambda client: (
                    client.ap_mac != target,
                    client.mac not in included,
                    client.mac,
                ),
            )
        )


STATIC_SOURCES: tuple[tuple[str, str, Literal['legacy', 'v2']], ...] = (
    ('clients', 'stat/sta', 'legacy'),
    ('wlans', 'rest/wlanconf', 'legacy'),
    ('profiles', 'rest/portconf', 'legacy'),
    ('networks', 'rest/networkconf', 'legacy'),
    ('health', 'stat/health', 'legacy'),
    ('sysinfo', 'stat/sysinfo', 'legacy'),
    ('ap_groups', 'apgroups', 'v2'),
)


def _merge_client_observations(rows: list[ClientObservation]) -> ClientObservation:
    """Retain agreed fields and make conflicting current observations explicitly unknown."""
    first = rows[0]
    if len(rows) == 1:
        return first
    fields = (
        'name',
        'wired',
        'active',
        'ap_mac',
        'band',
        'protocol',
        'mlo',
        'signal',
        'tx_rate',
        'rx_rate',
        'observed_at',
    )
    conflicts = tuple(
        sorted(
            field
            for field in fields
            if any(getattr(row, field) != getattr(first, field) for row in rows[1:])
        )
    )
    common = {
        key: value
        for key, value in first.raw.items()
        if all(key in row.raw and row.raw[key] == value for row in rows[1:])
    }
    common['mac'] = first.mac
    updates: dict[str, Any] = dict.fromkeys(conflicts)
    # A radio value cannot prove wireless operation when the same observation
    # disagrees about whether this identity is a wired client.
    if 'wired' in conflicts:
        updates.update(band=None, protocol=None, mlo=None)
        for key in ('radio', 'radio_band', 'radio_proto', 'proto', 'protocol', 'mlo', 'is_mlo'):
            common.pop(key, None)
    if conflicts:
        common.update(
            observation_conflict=True,
            conflicting_fields=conflicts,
            conflicting_observations=len(rows),
        )
    updates['raw'] = FrozenJSON(common)
    return first.model_copy(update=updates)


def device_macs(rows: tuple[Mapping[str, Any], ...]) -> tuple[str, ...]:
    """Return canonical unique device identities in deterministic order."""
    return tuple(sorted({mac for row in rows if (mac := mac_or_none(row.get('mac')))}))


def distinct_rows(rows: tuple[Mapping[str, Any], ...]) -> tuple[Mapping[str, Any], ...]:
    """Remove identical records without collapsing conflicting same-MAC observations."""
    unique: list[Mapping[str, Any]] = []
    for row in rows:
        if row not in unique:
            unique.append(row)
    return tuple(unique)


def bool_or_none(value: Any) -> bool | None:
    """Preserve explicit boolean observations only."""
    return value if isinstance(value, bool) else None


def number_or_none(value: Any) -> float | None:
    """Accept finite measured numbers without treating booleans as quantities."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None
