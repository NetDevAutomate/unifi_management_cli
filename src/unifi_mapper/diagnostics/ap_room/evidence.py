"""Owned immutable controller evidence and provenance shared by audit evaluators."""

import math
import os
from collections.abc import Iterator, Mapping
from pydantic import (
    Field,
    GetCoreSchemaHandler,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)
from pydantic_core import core_schema
from typing import Any, Literal
from unifi_mapper.core.utils.redact import mask_secret_values, mcp_secret_values, strip_secrets
from unifi_mapper.diagnostics.ap_room.request import (
    AuditRequest,
    FrozenModel,
    UTCDateTime,
    normalized_mac,
)


SourceStatus = Literal['Complete', 'Partial', 'Unknown', 'NotRequested']
SourceQuality = Literal['observed', 'derived', 'caller', 'catalogue', 'unknown']


def thaw(value: Any) -> Any:
    """Return an independently owned JSON-shaped copy of an immutable value."""
    if isinstance(value, Mapping):
        return {key: thaw(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(child) for child in value]
    return value


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return FrozenJSON(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(child) for child in value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        # Invalid controller scalars remain visibly invalid for numeric parsers,
        # while source evidence can still be encoded as strict finite JSON.
        return value if math.isfinite(value) else f'non-finite:{value}'
    raise ValueError(f'unsupported controller value type: {type(value).__name__}')


class FrozenJSON(Mapping[str, Any]):
    """A recursively immutable JSON object with exact integer/string counters.

    Lists become tuples, dictionaries become FrozenJSON, and construction copies
    every level. Use ``to_dict`` only when a consumer needs its own mutable copy.
    """

    __slots__ = ('_items',)

    def __init__(self, value: Mapping[str, Any] | None = None) -> None:
        """Take ownership of a copy of the supplied JSON object."""
        if hasattr(self, '_items'):
            raise TypeError('FrozenJSON cannot be reinitialized')
        source = {} if value is None else value
        if not isinstance(source, Mapping) or any(not isinstance(key, str) for key in source):
            raise ValueError('controller objects must have string keys')
        object.__setattr__(
            self, '_items', tuple((key, _freeze(source[key])) for key in sorted(source))
        )

    def __setattr__(self, name: str, value: Any) -> None:
        """Reject mutation of owned evidence."""
        raise TypeError('FrozenJSON is immutable')

    def __delattr__(self, name: str) -> None:
        """Reject deletion from published evidence."""
        raise TypeError('FrozenJSON is immutable')

    def __getitem__(self, key: str) -> Any:
        """Read a controller field without copying or changing its scalar type."""
        for field, value in self._items:
            if field == key:
                return value
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        """Iterate keys deterministically."""
        return (key for key, _ in self._items)

    def __len__(self) -> int:
        """Return the number of fields."""
        return len(self._items)

    def __hash__(self) -> int:
        """Hash recursively immutable contents."""
        return hash(self._items)

    def to_dict(self) -> dict[str, Any]:
        """Return a deep mutable copy suitable for existing pure helpers."""
        return {key: thaw(value) for key, value in self._items}

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        """Expose an ordinary JSON object in Pydantic schemas and serialization."""
        return core_schema.no_info_before_validator_function(
            lambda value: dict(value) if isinstance(value, Mapping) else value,
            core_schema.no_info_after_validator_function(
                cls,
                core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()),
            ),
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda value: value.to_dict()
            ),
        )


class Subject(FrozenModel):
    """Stable identity of an observation, measurement or requirement."""

    kind: str
    owner_mac: str | None = None
    bssid: str | None = None
    band: str | None = None
    port_index: int | None = None
    site: str | None = None
    id: str | None = None


class TargetIdentity(FrozenModel):
    """The selected AP's immutable site and MAC identity."""

    site: str
    mac: str
    name: str | None = None
    model: str | None = None
    state: int | str | None = None

    @field_validator('mac')
    @classmethod
    def normalize_identity(cls, value: str) -> str:
        """Require an exact target address."""
        return normalized_mac(value)


class EvidenceRef(FrozenModel):
    """A retained proof reference, or an explicit marker for clipped detail."""

    id: str
    source_id: str
    subject: Subject
    field_path: str = ''
    observed_at: UTCDateTime | None = None
    quality: SourceQuality = 'observed'
    retention: Literal['retained', 'clipped'] = 'retained'


class ControllerQuery(FrozenModel):
    """An internal relative controller query, never an arbitrary caller URL."""

    source_id: str
    path: str
    namespace: Literal['legacy', 'v2', 'integration'] = 'legacy'
    method: Literal['GET', 'POST'] = 'GET'
    parameters: FrozenJSON = Field(default_factory=FrozenJSON)

    @field_validator('path')
    @classmethod
    def relative_path(cls, value: str) -> str:
        """Reject external URLs, traversal and ambiguous path controls."""
        if (
            not value
            or '://' in value
            or value.startswith('//')
            or '\\' in value
            or '?' in value
            or '#' in value
            or '..' in value.split('/')
            or any(ord(char) < 32 for char in value)
        ):
            raise ValueError('query path must be an unambiguous relative controller path')
        return value


class SourcePage(FrozenModel):
    """One bounded response, stripped and owned before collector publication.

    ``payload`` is an object envelope. A raw list response is normalized to
    ``{"data": [...]}``; a malformed scalar must be classified by the adapter.
    """

    source_id: str
    site: str | None = None
    kind: str = 'controller'
    path: str = ''
    status: SourceStatus = 'Complete'
    http_status: int | None = None
    started_at: UTCDateTime
    ended_at: UTCDateTime
    started_monotonic: float
    ended_monotonic: float
    payload: FrozenJSON = Field(default_factory=FrozenJSON)
    sanitised_paths: tuple[str, ...] = ()
    error: str | None = None

    @model_validator(mode='before')
    @classmethod
    def own_safe_payload(cls, value: Any) -> Any:
        """Strip all nested secret fields while preserving their source paths."""
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        payload = thaw(data.get('payload', {}))
        if isinstance(payload, list):
            payload = {'data': payload}
        clean, removed = strip_secrets(payload, str(data.get('source_id', 'source')))
        data['payload'] = clean
        error = data.get('error')
        if isinstance(error, str):
            safe_error = mask_secret_values(error, mcp_secret_values(os.environ), limit=2048)
            if safe_error != error:
                removed.append(f'{data.get("source_id", "source")}.error')
            data['error'] = safe_error
        data['sanitised_paths'] = tuple(
            sorted(set(data.get('sanitised_paths', ())) | set(removed))
        )
        return data


class SourceSummary(FrozenModel):
    """Per-source coverage: exhaustion is separate from retention knowledge."""

    id: str
    kind: str
    path: str
    status: SourceStatus
    http_status: int | None = None
    started_at: UTCDateTime | None = None
    ended_at: UTCDateTime | None = None
    requested_start: UTCDateTime | None = None
    requested_end: UTCDateTime | None = None
    observed_start: UTCDateTime | None = None
    observed_end: UTCDateTime | None = None
    retention: Literal['Known', 'Unknown'] = 'Unknown'
    pages: int = Field(default=0, ge=0)
    records: int = Field(default=0, ge=0)
    examined: int = Field(default=0, ge=0)
    unique: int = Field(default=0, ge=0)
    matching: int = Field(default=0, ge=0)
    retained: int = Field(default=0, ge=0)
    stop_reason: str | None = None
    limits: FrozenJSON = Field(default_factory=FrozenJSON)
    reasons: tuple[str, ...] = ()


class DeviceSnapshot(FrozenModel):
    """A single accepted device list shared by every interval evaluator."""

    id: str
    site: str
    requested_at: UTCDateTime
    received_at: UTCDateTime
    requested_monotonic: float
    received_monotonic: float
    devices: tuple[FrozenJSON, ...] = ()
    source_id: str = 'device_list'
    sanitised_paths: tuple[str, ...] = ()

    @model_validator(mode='before')
    @classmethod
    def own_safe_devices(cls, value: Any) -> Any:
        """Copy and strip source records before sharing them with evaluators."""
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        clean, removed = strip_secrets(
            thaw(data.get('devices', ())), f'{data.get("id", "snapshot")}.devices'
        )
        data['devices'] = clean
        data['sanitised_paths'] = tuple(
            sorted(set(data.get('sanitised_paths', ())) | set(removed))
        )
        return data


Snapshot = DeviceSnapshot


class Capture(FrozenModel):
    """Accepted capture identities and independently observed scheduling times."""

    baseline_id: str | None = None
    followup_id: str | None = None
    due_at: UTCDateTime | None = None
    started_at: UTCDateTime | None = None
    received_at: UTCDateTime | None = None
    started_device_snapshots: int = Field(default=0, ge=0)
    accepted_device_snapshots: int = Field(default=0, ge=0)
    scheduling_delay_seconds: float | None = Field(default=None, ge=0)


class ClientObservation(FrozenModel):
    """One explicitly observed client, without inferred capabilities."""

    site: str
    mac: str
    name: str | None = None
    wired: bool | None = None
    active: bool | None = None
    ap_mac: str | None = None
    band: str | None = None
    protocol: str | None = None
    mlo: bool | None = None
    signal: StrictFloat | StrictInt | None = None
    tx_rate: StrictFloat | StrictInt | None = None
    rx_rate: StrictFloat | StrictInt | None = None
    observed_at: UTCDateTime | None = None
    source_id: str = 'clients'
    evidence_refs: tuple[str, ...] = ()
    raw: FrozenJSON = Field(default_factory=FrozenJSON)
    sanitised_paths: tuple[str, ...] = ()

    @model_validator(mode='before')
    @classmethod
    def own_safe_raw(cls, value: Any) -> Any:
        """Protect this public construction boundary as well as HTTP collection."""
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        clean, removed = strip_secrets(thaw(data.get('raw', {})), 'client.raw')
        data['raw'] = clean
        data['sanitised_paths'] = tuple(
            sorted(set(data.get('sanitised_paths', ())) | set(removed))
        )
        return data


class AssociationObservation(FrozenModel):
    """An exact client/AP association decoded from structured event fields."""

    site: str
    client_mac: str
    ap_mac: str
    observed_at: UTCDateTime
    event_kind: str
    role: Literal['from', 'to', 'associated'] = 'associated'
    band: str | None = None
    protocol: str | None = None
    source_id: str = 'history'
    evidence_refs: tuple[str, ...] = ()


class ChangeObservation(FrozenModel):
    """A configuration/change fact scoped to the affected owner and interface."""

    site: str
    owner_mac: str
    observed_at: UTCDateTime
    kind: str
    radio: str | None = None
    band: str | None = None
    bssid: str | None = None
    port_index: int | None = None
    source_id: str = 'history'
    evidence_refs: tuple[str, ...] = ()


class AuditEvidence(FrozenModel):
    """All immutable evidence admitted by one collector run."""

    request: AuditRequest
    target: TargetIdentity
    snapshots: tuple[DeviceSnapshot, ...] = ()
    capture: Capture = Field(default_factory=Capture)
    sources: tuple[SourceSummary, ...] = ()
    clients: tuple[ClientObservation, ...] = ()
    associations: tuple[AssociationObservation, ...] = ()
    changes: tuple[ChangeObservation, ...] = ()
    ports: tuple[FrozenJSON, ...] = ()
    power: tuple[FrozenJSON, ...] = ()
    attachments: tuple[FrozenJSON, ...] = ()
    wlans: tuple[FrozenJSON, ...] = ()
    ap_groups: tuple[FrozenJSON, ...] = ()
    networks: tuple[FrozenJSON, ...] = ()
    profiles: tuple[FrozenJSON, ...] = ()
    controller: FrozenJSON = Field(default_factory=FrozenJSON)
    wan: FrozenJSON = Field(default_factory=FrozenJSON)
    records: FrozenJSON = Field(default_factory=FrozenJSON)
    evidence: tuple[EvidenceRef, ...] = ()
    sanitised_paths: tuple[str, ...] = ()
    execution: Literal['finished', 'deadline'] = 'finished'
    errors: tuple[str, ...] = ()

    @model_validator(mode='before')
    @classmethod
    def own_safe_records(cls, value: Any) -> Any:
        """Strip auxiliary record inputs even when constructed without a reader."""
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        removed = set(data.get('sanitised_paths', ()))
        for name in (
            'records',
            'controller',
            'wan',
            'wlans',
            'ap_groups',
            'networks',
            'profiles',
            'ports',
            'power',
            'attachments',
        ):
            if name in data:
                data[name], paths = strip_secrets(thaw(data[name]), f'evidence.{name}')
                removed.update(paths)
        for client in data.get('clients', ()):
            removed.update(getattr(client, 'sanitised_paths', ()))
        data['sanitised_paths'] = tuple(sorted(removed))
        return data
