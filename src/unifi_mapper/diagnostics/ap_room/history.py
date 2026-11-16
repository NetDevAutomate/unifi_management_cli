"""Async-owned, bounded history pages and exact structured event decoding."""

import anyio
import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pydantic import Field
from typing import Any, Literal
from unifi_mapper.diagnostics.ap_room.evidence import (
    AssociationObservation,
    ChangeObservation,
    ControllerQuery,
    EvidenceRef,
    FrozenJSON,
    SourcePage,
    SourceSummary,
    Subject,
)
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, FrozenModel, normalized_mac
from unifi_mapper.port_history import SYSTEM_LOG_CLASS_FILTERS


HISTORY_SOURCES: tuple[tuple[str, str, Literal['legacy', 'v2'], Literal['GET', 'POST']], ...] = (
    ('stat_event', 'stat/event', 'legacy', 'POST'),
    ('alarms', 'list/alarm', 'legacy', 'GET'),
    ('device_alert', 'system-log/device-alert', 'v2', 'POST'),
    ('admin_activity', 'system-log/admin-activity', 'v2', 'POST'),
    ('update_alert', 'system-log/update-alert', 'v2', 'POST'),
    ('client_alert', 'system-log/client-alert', 'v2', 'POST'),
)

_CLIENT_MAC_KEYS = ('user', 'client', 'client_mac', 'clientMac', 'clientMacAddress')
_AP_MAC_KEYS = ('ap', 'ap_mac', 'apMac', 'apMacAddress')
_OWNER_MAC_KEYS = ('device_mac', 'deviceMac', *_AP_MAC_KEYS, 'sw', 'mac', 'device')


class HistoryResult(FrozenModel):
    """The immutable history prefix accepted after each completed page."""

    sources: tuple[SourceSummary, ...] = ()
    records: FrozenJSON = Field(default_factory=FrozenJSON)
    associations: tuple[AssociationObservation, ...] = ()
    changes: tuple[ChangeObservation, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()


def event_time(record: Mapping[str, Any]) -> datetime | None:
    """Read only an explicit, parseable event timestamp."""
    for key in ('time', 'timestamp', 'datetime', 'date', 'occurred_at'):
        value = record.get(key)
        if isinstance(value, str) and ('T' in value or '-' in value):
            try:
                parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
                if parsed.tzinfo is not None:
                    return parsed
            except ValueError:
                pass
        parsed = timestamp_or_none(value)
        if parsed is not None:
            return parsed
    return None


def event_key(record: Mapping[str, Any]) -> str:
    """Read the explicit event discriminator."""
    for key in ('key', 'event', 'type', 'category'):
        value = record.get(key)
        if isinstance(value, str):
            return value
    return ''


def event_identity(record: Mapping[str, Any]) -> str:
    """Prefer controller identity; fingerprint content when there is no event ID."""
    identity = record.get('_id', record.get('id'))
    if isinstance(identity, (str, int)) and not isinstance(identity, bool) and str(identity):
        if len(str(identity)) <= 512:
            return str(identity)
        return hashlib.sha256(str(identity).encode()).hexdigest()
    fields = _fields(record)
    stamp = event_time(record)
    fingerprint = {
        'time': stamp.isoformat() if stamp else None,
        'event': event_key(record),
        'site': fields.get('site'),
        'client': _mac(fields, *_CLIENT_MAC_KEYS),
        'ap': _mac(fields, *_AP_MAC_KEYS),
        'owner': _mac(fields, *_OWNER_MAC_KEYS),
        'affected_owners': fields.get('_affected_device_macs', ()),
        'from': _mac(fields, 'ap_from', 'from_ap', 'from_ap_mac', 'fromApMac'),
        'to': _mac(fields, 'ap_to', 'to_ap', 'to_ap_mac', 'toApMac'),
        'radio': fields.get('radio'),
        'band': fields.get('band'),
        'association_scope': {
            role: _association_scope(fields, role) for role in ('associated', 'from', 'to')
        },
        'port': fields.get('port_idx', fields.get('port')),
        'bssid': _mac(fields, 'bssid'),
        'message': fields.get('msg', fields.get('message')),
    }
    return hashlib.sha256(
        json.dumps(
            fingerprint,
            sort_keys=True,
            separators=(',', ':'),
            default=str,
        ).encode()
    ).hexdigest()[:24]


def _mac(record: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, Mapping):
            value = value.get('mac', value.get('macAddress'))
        result = mac_or_none(value)
        if result:
            return result
    return None


def _fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize supported structured schemas for matching, decoding and fingerprints."""
    fields = dict(record)
    for key in ('parameters', 'data', 'details'):
        value = record.get(key)
        if isinstance(value, Mapping):
            fields.update(value)
    for parameter, keys in (
        ('CLIENT', ('client_mac',)),
        ('DEVICE', ('ap_mac', 'device_mac')),
        ('DEVICE_FROM', ('ap_from',)),
        ('DEVICE_TO', ('ap_to',)),
    ):
        value = fields.get(parameter)
        mac = mac_or_none(value.get('id')) if isinstance(value, Mapping) else None
        if mac:
            for key in keys:
                fields[key] = mac
    current_radio = _parameter_text(fields, 'RADIO_BAND', 'name') or _parameter_text(
        fields, 'CHANNEL', 'radio_band'
    )
    previous_radio = _parameter_text(fields, 'PREVIOUS_RADIO_BAND', 'name') or _parameter_text(
        fields, 'PREVIOUS_CHANNEL', 'radio_band'
    )
    if current_radio:
        fields['radio'] = current_radio
        fields['radio_to'] = current_radio
    if previous_radio:
        fields['radio_from'] = previous_radio

    affected: set[str] = set()
    meta = fields.get('meta')
    if isinstance(meta, Mapping) and meta.get('collection') == 'device':
        if mac := mac_or_none(meta.get('id')):
            affected.add(mac)
            fields.setdefault('device_mac', mac)
    updates_sources = (
        fields.get('updates'),
        meta.get('updates') if isinstance(meta, Mapping) else None,
    )
    for updates in updates_sources:
        if isinstance(updates, Mapping):
            updates = (updates,)
        if not isinstance(updates, (tuple, list)):
            continue
        for update in updates:
            if not isinstance(update, Mapping) or update.get('reference_collection') != 'device':
                continue
            for key in ('old_value', 'new_value'):
                value = update.get(key)
                values = value if isinstance(value, (tuple, list)) else (value,)
                affected.update(mac for item in values if (mac := mac_or_none(item)))
    fields['_affected_device_macs'] = tuple(sorted(affected))
    return fields


def _parameter_text(fields: Mapping[str, Any], parameter: str, attribute: str) -> str | None:
    """Read one explicit parameter attribute, without interpreting display text."""
    value = fields.get(parameter)
    return text_or_none(value.get(attribute)) if isinstance(value, Mapping) else None


def _association_scope(fields: Mapping[str, Any], role: str) -> tuple[str | None, str | None]:
    """Use identical role-specific capability fields for decoding and deduplication."""
    suffix = '' if role == 'associated' else f'_{role}'
    return (
        text_or_none(fields.get(f'radio{suffix}', fields.get(f'band{suffix}'))),
        text_or_none(fields.get(f'proto{suffix}', fields.get(f'protocol{suffix}'))),
    )


def decode_event(
    record: Mapping[str, Any],
    site: str,
    source_id: str,
    evidence_id: str,
) -> tuple[tuple[AssociationObservation, ...], tuple[ChangeObservation, ...]]:
    """Decode explicit AP/client and owner/interface facts without name or text guesses."""
    fields = _fields(record)
    stamp = event_time(record)
    if stamp is None or fields.get('site', site) != site:
        return (), ()
    key = event_key(record)
    normalized = key.upper().replace('-', '_').replace(' ', '_')
    client = _mac(fields, *_CLIENT_MAC_KEYS)
    associations: list[AssociationObservation] = []
    if client and ('ROAM' in normalized or 'CONNECTED' in normalized):
        owners: tuple[tuple[Literal['from', 'to', 'associated'], str | None], ...] = (
            (
                ('from', _mac(fields, 'ap_from', 'from_ap', 'from_ap_mac', 'fromApMac')),
                ('to', _mac(fields, 'ap_to', 'to_ap', 'to_ap_mac', 'toApMac')),
            )
            if 'ROAM' in normalized
            else (('associated', _mac(fields, *_AP_MAC_KEYS)),)
        )
        for role, ap in owners:
            if ap:
                band, protocol = _association_scope(fields, role)
                associations.append(
                    AssociationObservation(
                        site=site,
                        client_mac=client,
                        ap_mac=ap,
                        observed_at=stamp,
                        event_kind=key,
                        role=role,
                        band=band,
                        protocol=protocol,
                        source_id=source_id,
                        evidence_refs=(evidence_id,),
                    )
                )
    owner = _mac(fields, *_OWNER_MAC_KEYS)
    change_owners: set[str] = set(fields['_affected_device_macs'])
    if owner:
        change_owners.add(owner)
    changes: list[ChangeObservation] = []
    if change_owners and (
        normalized
        in (
            'ADMIN_CHANGED_DEVICE',
            'AP_CHANGED_CHANNELS',
            'MADE_CHANGES_ONE_SETTING_OBJECT',
            'MADE_CHANGES_MULTIPLE_SETTING_OBJECTS',
        )
        or any(
            word in normalized
            for word in (
                'CONFIG_CHANGED',
                'CONFIGURATION_CHANGED',
                'CHANNEL_CHANGED',
                'PROVDONE',
                'PROVISIONED',
                'RESTARTED',
                'REBOOTED',
            )
        )
    ):
        port = fields.get('port_idx', fields.get('port'))
        for owner in sorted(change_owners):
            changes.append(
                ChangeObservation(
                    site=site,
                    owner_mac=owner,
                    observed_at=stamp,
                    kind=key,
                    radio=text_or_none(fields.get('radio')),
                    band=text_or_none(fields.get('band')),
                    bssid=_mac(fields, 'bssid'),
                    port_index=port
                    if isinstance(port, int) and not isinstance(port, bool)
                    else None,
                    source_id=source_id,
                    evidence_refs=(evidence_id,),
                )
            )
    return tuple(associations), tuple(changes)


class HistoryReader:
    """Own page loops on the event loop; one injected read admits one logical query."""

    def __init__(
        self,
        read: Callable[[ControllerQuery, float], Awaitable[SourcePage | None]],
        policy: AuditPolicy,
        site: str,
        target_mac: str,
        owner_macs: tuple[str, ...],
        client_macs: tuple[str, ...],
    ) -> None:
        """Bind one audit window to its read admission and immutable policy."""
        self.read, self.policy, self.site, self.target_mac = read, policy, site, target_mac
        self.owner_macs, self.client_macs = set(owner_macs), set(client_macs)
        self.accepted = HistoryResult()
        self.examined = 0
        self.retained = 0

    async def collect(
        self,
        until: datetime,
        hours: int,
        deadline: float,
        publish: Callable[[HistoryResult], None],
    ) -> HistoryResult:
        """Use the same final-capture window for every history source."""
        since = until - timedelta(hours=hours)
        self.accepted = HistoryResult(
            sources=tuple(
                SourceSummary(
                    id=source_id,
                    kind='history',
                    path=path,
                    status='Unknown',
                    stop_reason='not_started',
                    requested_start=since,
                    requested_end=until,
                    limits=FrozenJSON(
                        {
                            'max_pages': self.policy.max_history_pages,
                            'max_examined_events': self.policy.max_examined_events,
                            'max_retained_events': self.policy.max_retained_events,
                            'max_queries': self.policy.max_queries,
                        }
                    ),
                )
                for source_id, path, _, _ in HISTORY_SOURCES
            )
        )
        publish(self.accepted)
        for source_id, path, namespace, method in HISTORY_SOURCES:
            summary = next(item for item in self.accepted.sources if item.id == source_id)
            seen: set[str] = set()
            retained: list[FrozenJSON] = []
            for page_index in range(self.policy.max_history_pages):
                if self.examined >= self.policy.max_examined_events:
                    summary = self._stopped(summary, 'row_limit')
                    break
                summary = self._stopped(summary, 'in_progress')
                self._publish(summary, retained, publish)
                parameters: dict[str, Any] = {}
                size = self.policy.history_page_size
                if source_id == 'stat_event':
                    parameters = {
                        '_sort': '-time',
                        'within': hours,
                        'type': None,
                        '_start': page_index * size,
                        '_limit': size,
                    }
                elif namespace == 'v2':
                    parameters = {
                        'pageNumber': page_index,
                        'pageSize': size,
                        'timestampFrom': int(since.timestamp() * 1000),
                        'timestampTo': int(until.timestamp() * 1000),
                        **SYSTEM_LOG_CLASS_FILTERS[path.rsplit('/', 1)[-1]],
                    }
                query = ControllerQuery(
                    source_id=source_id,
                    path=path,
                    namespace=namespace,
                    method=method,
                    parameters=FrozenJSON(parameters),
                )
                try:
                    page = await self.read(query, deadline)
                except TimeoutError:
                    self._interrupted('deadline', publish)
                    raise
                except anyio.get_cancelled_exc_class():
                    reason = (
                        'deadline'
                        if anyio.current_effective_deadline() <= anyio.current_time()
                        else 'cancelled'
                    )
                    self._interrupted(reason, publish)
                    raise
                if page is None:
                    summary = self._stopped(summary, 'query_limit')
                    break
                summary = summary.model_copy(
                    update={
                        'started_at': summary.started_at or page.started_at,
                        'ended_at': page.ended_at,
                        'http_status': page.http_status,
                    }
                )
                if page.status != 'Complete':
                    summary = self._stopped(summary, 'source_failure', page.error)
                    break

                try:
                    rows = object_rows(page.payload)
                except ValueError as error:
                    summary = self._stopped(summary, 'malformed_envelope', str(error))
                    break
                unique = matching = examined = kept = 0
                stamps: list[datetime] = []
                for record in rows:
                    if self.examined >= self.policy.max_examined_events:
                        break
                    self.examined += 1
                    examined += 1
                    identity = event_identity(record)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    unique += 1
                    stamp = event_time(record)
                    if stamp:
                        stamps.append(stamp)
                    if stamp is None or not since <= stamp <= until:
                        continue
                    fields = _fields(record)
                    if fields.get('site', self.site) != self.site:
                        continue
                    evidence_id = f'{source_id}:{identity}'
                    associations, changes = decode_event(record, self.site, source_id, evidence_id)
                    target_match = any(item.ap_mac == self.target_mac for item in associations)
                    owner_match = any(item.owner_mac in self.owner_macs for item in changes)
                    direct = _mac(fields, *_OWNER_MAC_KEYS)
                    client = _mac(fields, *_CLIENT_MAC_KEYS)
                    if not (
                        target_match
                        or owner_match
                        or direct in self.owner_macs
                        or client in self.client_macs
                    ):
                        continue
                    matching += 1
                    keep = self.retained < self.policy.max_retained_events
                    if keep:
                        retained.append(
                            FrozenJSON(
                                {
                                    **record,
                                    'evidence_id': evidence_id,
                                    'source_id': source_id,
                                    'observed_at': stamp.isoformat(),
                                }
                            )
                        )
                        self.retained += 1
                        kept += 1
                    ref = EvidenceRef(
                        id=evidence_id,
                        source_id=source_id,
                        subject=Subject(kind='event', site=self.site, owner_mac=direct),
                        observed_at=stamp,
                        retention='retained' if keep else 'clipped',
                    )
                    self.accepted = self.accepted.model_copy(
                        update={
                            'associations': (*self.accepted.associations, *associations),
                            'changes': (*self.accepted.changes, *changes),
                            'evidence': (*self.accepted.evidence, ref),
                        }
                    )
                spans = ([summary.observed_start] if summary.observed_start else []) + stamps
                ends = ([summary.observed_end] if summary.observed_end else []) + stamps
                summary = summary.model_copy(
                    update={
                        'status': 'Partial',
                        'stop_reason': 'in_progress',
                        'pages': summary.pages + 1,
                        'records': summary.records + len(rows),
                        'examined': summary.examined + examined,
                        'unique': summary.unique + unique,
                        'matching': summary.matching + matching,
                        'retained': summary.retained + kept,
                        'observed_start': min(spans) if spans else None,
                        'observed_end': max(ends) if ends else None,
                    }
                )
                if examined < len(rows):
                    summary = self._stopped(summary, 'row_limit')
                    break
                if rows and not unique:
                    summary = self._stopped(summary, 'repeated_page')
                    break
                totals = (
                    page.payload.get(key)
                    for key in ('totalElements', 'total_elements', 'totalCount', 'total')
                )
                total = next(
                    (
                        value
                        for value in totals
                        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                    ),
                    None,
                )
                if (
                    source_id == 'alarms'
                    or len(rows) < size
                    or (total is not None and len(seen) >= total)
                ):
                    summary = summary.model_copy(
                        update={
                            'status': 'Complete',
                            'stop_reason': 'exhausted',
                        }
                    )
                    break
                if page_index + 1 == self.policy.max_history_pages:
                    summary = self._stopped(summary, 'page_limit')
                    break
                self._publish(summary, retained, publish)
            self._publish(summary, retained, publish)
        return self.accepted

    def _interrupted(self, reason: str, publish: Callable[[HistoryResult], None]) -> None:
        """Finalize active and not-yet-attempted sources without admitting another query."""
        self.accepted = self.accepted.model_copy(
            update={
                'sources': tuple(
                    self._stopped(item, reason)
                    if item.stop_reason in ('not_started', 'in_progress')
                    else item
                    for item in self.accepted.sources
                ),
            }
        )
        publish(self.accepted)

    @staticmethod
    def _stopped(summary: SourceSummary, reason: str, error: str | None = None) -> SourceSummary:
        return summary.model_copy(
            update={
                'status': 'Partial' if summary.unique else 'Unknown',
                'stop_reason': reason,
                'reasons': (*summary.reasons, error) if error else summary.reasons,
            }
        )

    def _publish(
        self,
        summary: SourceSummary,
        retained: list[FrozenJSON],
        publish: Callable[[HistoryResult], None],
    ) -> None:
        if summary.matching > summary.retained:
            summary = summary.model_copy(
                update={
                    'status': 'Partial',
                    'reasons': tuple(sorted(set(summary.reasons) | {'retained_limit'})),
                }
            )
        sources = tuple(
            summary if item.id == summary.id else item for item in self.accepted.sources
        )
        records = self.accepted.records.to_dict()
        records[summary.id] = tuple(retained)
        records['history'] = tuple(
            row for source_id, *_ in HISTORY_SOURCES for row in records.get(source_id, ())
        )
        self.accepted = self.accepted.model_copy(
            update={
                'sources': sources,
                'records': FrozenJSON(records),
            }
        )
        publish(self.accepted)


def object_rows(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """Validate a controller list envelope instead of turning malformed data into empty."""
    meta = payload.get('meta')
    if isinstance(meta, Mapping) and meta.get('rc', 'ok') != 'ok':
        raise ValueError('controller response reports an unsuccessful result')
    rows = payload.get('data')
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, Mapping) for row in rows):
        raise ValueError('controller list response has no valid data array')
    return tuple(rows)


def mac_or_none(value: Any) -> str | None:
    """Parse only complete MAC identities."""
    try:
        return normalized_mac(value)
    except ValueError:
        return None


def text_or_none(value: Any, limit: int = 512) -> str | None:
    """Bound a text observation while leaving absent values unknown."""
    return value[:limit] if isinstance(value, str) and value else None


def timestamp_or_none(value: Any) -> datetime | None:
    """Parse finite seconds or milliseconds without inventing receipt timestamps."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        if number > 100_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, UTC)
    except (ValueError, OverflowError, OSError):
        return None
