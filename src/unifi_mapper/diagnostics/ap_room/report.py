"""Canonical typed and sanitized output of an AP room audit."""

import os
from collections.abc import Mapping
from pydantic import BaseModel, Field, StrictFloat, StrictInt, model_validator
from typing import Any, Literal
from unifi_mapper.core.utils.redact import mask_secret_values, mcp_secret_values, strip_secrets
from unifi_mapper.diagnostics.ap_room.evidence import (
    Capture,
    EvidenceRef,
    FrozenJSON,
    SourceStatus,
    SourceSummary,
    Subject,
    TargetIdentity,
)
from unifi_mapper.diagnostics.ap_room.request import AuditRequest, FrozenModel, UTCDateTime


class ResultSection(FrozenModel):
    """A section status with explicitly named, immutable facts."""

    status: SourceStatus = 'Unknown'
    reasons: tuple[str, ...] = ()
    facts: FrozenJSON = Field(default_factory=FrozenJSON)


class Measurement(FrozenModel):
    """One metric with its own owner time, validity and provenance."""

    name: str
    subject: Subject
    value: StrictInt | StrictFloat | None = None
    unit: str
    validity: Literal['Valid', 'Unknown'] = 'Unknown'
    reason: str | None = None
    elapsed_seconds: float | None = Field(default=None, gt=0)
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def unknown_has_no_value(self) -> 'Measurement':
        """Prevent an unavailable fact from being presented as a measured value."""
        if self.validity == 'Unknown' and self.value is not None:
            raise ValueError('unknown measurement must not contain a numeric value')
        if self.validity == 'Valid' and self.value is None:
            raise ValueError('valid measurement must contain a numeric value')
        return self


class SamplingAssessment(FrozenModel):
    """Metrics from the one shared snapshot pair, or an explicit disabled state."""

    status: SourceStatus = 'NotRequested'
    reasons: tuple[str, ...] = ()
    snapshot_ids: tuple[str, ...] = ()
    metrics: tuple[Measurement, ...] = ()
    partial_coverage: bool | None = None
    current_radios: tuple[FrozenJSON, ...] = ()


class Requirement(FrozenModel):
    """One prerequisite atom whose absence remains an explicit unknown."""

    feature: str
    key: str
    subject: Subject
    applicability: Literal['Applicable', 'NotApplicable'] = 'Applicable'
    status: Literal['Met', 'NotMet', 'Unknown', 'NotApplicable']
    reason: str
    evidence_refs: tuple[str, ...] = ()
    required_action: str | None = None


class FeatureReadiness(FrozenModel):
    """An independent feature and the full set of atoms controlling it."""

    feature: str
    status: Literal['Ready', 'NotReady', 'Unconfirmed', 'NotApplicable']
    requirements: tuple[Requirement, ...] = ()


class GoalAssessment(FrozenModel):
    """An evidence-led outcome without predicted gains or purchase advice."""

    goal: Literal['speed', 'coverage', 'reliability', 'value']
    result: Literal[
        'ObservedOpportunity',
        'NoObservedOpportunity',
        'Unknown',
        'NotAssessed',
        'InsufficientEvidence',
        'WithinBudget',
        'ExceedsBudget',
        'NotComparable',
    ]
    explanation: str = ''
    limitations: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()


class Finding(FrozenModel):
    """A bounded conclusion whose supporting proof IDs remain available."""

    code: str
    subject: Subject
    severity: Literal['info', 'warning', 'error']
    explanation: str
    evidence_refs: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    action: str | None = None


class ClientAssessment(FrozenModel):
    """Separate current associations, proven visitors and caller assertions."""

    status: SourceStatus = 'Unknown'
    reasons: tuple[str, ...] = ()
    current_on_target: tuple[str, ...] = ()
    recent_visitors: tuple[str, ...] = ()
    caller_included: tuple[str, ...] = ()
    demonstrated_recent_visitor_count: int | None = Field(default=None, ge=0)
    unknown_recent_visitor_count: int | None = Field(default=None, ge=0)
    count_is_lower_bound: bool | None = None
    wifi7_demonstrated_addresses: tuple[str, ...] = ()
    six_ghz_opportunity: Literal['ObservedOpportunity', 'NoObservedOpportunity', 'Unknown'] = (
        'Unknown'
    )
    requirements: tuple[Requirement, ...] = ()
    records: tuple[FrozenJSON, ...] = ()
    evidence_refs: tuple[str, ...] = ()


class HistoryAssessment(ResultSection):
    """Bounded history detail plus explicit query and retention gaps."""

    records: tuple[FrozenJSON, ...] = ()
    match_rows_omitted: int = Field(default=0, ge=0)
    retention_coverage: Literal['Known', 'Unknown'] = 'Unknown'


class AttachmentAssessment(ResultSection):
    """Physical path, power and mesh facts with independent requirements."""

    requirements: tuple[Requirement, ...] = ()


class WlanAssessment(ResultSection):
    """WLAN facts and the prerequisites belonging to each feature."""

    requirements: tuple[Requirement, ...] = ()


class WanAssessment(ResultSection):
    """Dated WAN observations, never an undated current speed claim."""

    observed_at: UTCDateTime | None = None
    age_seconds: float | None = Field(default=None, ge=0)


class UpgradeAssessment(FrozenModel):
    """One candidate comparison preserving all requirement and goal outcomes."""

    status: SourceStatus
    candidate_model: str
    current_model: str | None = None
    reasons: tuple[str, ...] = ()
    requirements: tuple[Requirement, ...] = ()
    features: tuple[FeatureReadiness, ...] = ()
    hardware_changes: tuple[FrozenJSON, ...] = ()
    opportunities: tuple[FrozenJSON, ...] = ()
    cost_context: FrozenJSON | None = None
    goals: tuple[GoalAssessment, ...] = ()
    facts: FrozenJSON = Field(default_factory=FrozenJSON)
    catalogue: FrozenJSON = Field(default_factory=FrozenJSON)


class Truncation(FrozenModel):
    """Separate counts and limits for omitted rows, text, proof and encoding."""

    row_limit: int | None = Field(default=None, ge=0)
    rows_omitted: int = Field(default=0, ge=0)
    text_limit: int | None = Field(default=None, ge=0)
    text_omitted: int = Field(default=0, ge=0)
    evidence_limit: int | None = Field(default=None, ge=0)
    evidence_omitted: int = Field(default=0, ge=0)
    output_byte_limit: int | None = Field(default=None, ge=0)
    encoded_bytes: int | None = Field(default=None, ge=0)


def _plain(value: Any) -> Any:
    """Normalize nested models before the single safe-construction boundary."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode='json')
    if isinstance(value, Mapping):
        return {key: _plain(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(child) for child in value]
    return value


def _safe_report_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    clean, removed = strip_secrets(_plain(value))
    changed: list[str] = []
    known_secrets = mcp_secret_values(os.environ)

    def text_safe(item: Any, path: str) -> Any:
        if isinstance(item, dict):
            return {
                key: text_safe(child, f'{path}.{key}' if path else key)
                for key, child in item.items()
            }
        if isinstance(item, list):
            return [text_safe(child, f'{path}[{index}]') for index, child in enumerate(item)]
        if isinstance(item, str):
            # Length budgeting is a separate finalization operation. This pass
            # preserves content except secret values and unsafe control bytes.
            safe = mask_secret_values(item, known_secrets, limit=max(len(item) * 3, 1))
            safe = ''.join(char for char in safe if ord(char) >= 32 or char in '\n\t')
            if safe != item:
                changed.append(path)
            return safe
        return item

    output = text_safe(clean, '')
    output['sanitised_paths'] = sorted(
        set(output.get('sanitised_paths', ())) | set(removed) | set(changed)
    )
    return output


class APRoomReport(FrozenModel):
    """One immutable safe report shared unchanged by CLI and MCP serializers."""

    schema_version: Literal[1] = 1
    request: AuditRequest
    execution: Literal['finished', 'deadline'] = 'finished'
    target: TargetIdentity
    capture: Capture = Field(default_factory=Capture)
    sources: tuple[SourceSummary, ...] = ()
    clients: ClientAssessment = Field(default_factory=ClientAssessment)
    history: HistoryAssessment = Field(default_factory=HistoryAssessment)
    sampling: SamplingAssessment = Field(default_factory=SamplingAssessment)
    attachment: AttachmentAssessment = Field(default_factory=AttachmentAssessment)
    wlans: WlanAssessment = Field(default_factory=WlanAssessment)
    wan: WanAssessment = Field(default_factory=WanAssessment)
    comparison: UpgradeAssessment | None = None
    findings: tuple[Finding, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    truncation: Truncation = Field(default_factory=Truncation)
    errors: tuple[str, ...] = ()
    sanitised_paths: tuple[str, ...] = ()

    @model_validator(mode='before')
    @classmethod
    def safe_construction(cls, value: Any) -> Any:
        """Make ordinary model serialization as safe as the explicit JSON view."""
        return _safe_report_dict(value) if isinstance(value, Mapping) else value

    @model_validator(mode='after')
    def resolve_evidence(self) -> 'APRoomReport':
        """Reject dangling proof references and duplicate proof identities."""
        available = {reference.id for reference in self.evidence}
        if len(available) != len(self.evidence):
            raise ValueError('duplicate evidence IDs')
        requested: set[str] = set()

        def collect(value: Any) -> None:
            if isinstance(value, dict):
                refs = value.get('evidence_refs')
                if isinstance(refs, list):
                    requested.update(reference for reference in refs if isinstance(reference, str))
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(self.model_dump(mode='json'))
        missing = requested - available
        if missing:
            raise ValueError(f'unresolved evidence IDs: {", ".join(sorted(missing))}')
        return self

    def to_json_dict(self) -> dict[str, Any]:
        """Return a defensive safe copy with the same canonical JSON shape."""
        return _safe_report_dict(self.model_dump(mode='json'))
