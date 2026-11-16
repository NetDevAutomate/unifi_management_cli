"""Offline, explicitly sourced access-point capabilities and prerequisite rules."""

import yaml
from datetime import date
from hashlib import sha256
from importlib.resources import files
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator, model_validator
from typing import Any, Literal


class CatalogueValue(BaseModel):
    """Immutable catalogue values reject unknown fields and nonfinite numbers."""

    model_config = ConfigDict(frozen=True, extra='forbid', allow_inf_nan=False)


class ClaimSource(CatalogueValue):
    """The recorded source for one factual field or prerequisite rule."""

    field: str
    source_url: str
    verified_date: date
    retrieved_text_sha256: str | None = None


class BandStreams(CatalogueValue):
    """A documented spatial-stream count for one explicitly identified band."""

    band_ghz: FiniteFloat
    streams: int = Field(gt=0)


class PowerAmount(CatalogueValue):
    """Watts at an explicit measurement boundary; PSE and PD are not equivalent."""

    watts: FiniteFloat = Field(ge=0)
    boundary: Literal['PSE', 'PD']

    @field_validator('watts', mode='before')
    @classmethod
    def reject_boolean(cls, value: Any) -> Any:
        """Do not interpret true/false telemetry as measured watts."""
        if isinstance(value, bool):
            raise ValueError('power must not be a boolean')
        return value


class RadioFeatureRule(CatalogueValue):
    """Explicit feature prerequisites; each missing dimension stays unknown."""

    supported: bool | None = None
    minimum_network_version: str | None = None
    minimum_firmware_version: str | None = None
    accepted_security_modes: tuple[str, ...] | None = None
    requires_pmf: bool | None = None
    allowed_regions: tuple[str, ...] | None = None
    required_bands_ghz: tuple[FiniteFloat, ...] | None = None


class MeshRule(CatalogueValue):
    """Separately verified mesh support and compatible peer families."""

    supported: bool | None = None
    accepted_peer_families: tuple[str, ...] | None = None


class CatalogueEntry(CatalogueValue):
    """Known capabilities; absent dimensions are unknown, never guessed."""

    model: str
    aliases: tuple[str, ...] = ()
    source_url: str | None = None
    bands_ghz: tuple[FiniteFloat, ...] | None = None
    spatial_streams_by_band: tuple[BandStreams, ...] | None = None
    ethernet_max_mbps: int | None = Field(default=None, gt=0)
    power_method_label: str | None = None
    maximum_device_consumption_w: FiniteFloat | None = Field(default=None, ge=0)
    minimum_network_version: str | None = None
    advertised_coverage_m2: FiniteFloat | None = Field(default=None, gt=0)
    accepted_supply_families: tuple[str, ...] | None = None
    reserved_power: PowerAmount | None = None
    six_ghz: RadioFeatureRule | None = None
    mlo: RadioFeatureRule | None = None
    mesh: MeshRule | None = None
    supported_mountings: tuple[Literal['ceiling', 'wall'], ...] | None = None
    supported_environments: tuple[Literal['indoor', 'outdoor'], ...] | None = None
    provenance: tuple[ClaimSource, ...] = ()


class CatalogueDocument(CatalogueValue):
    """Versioned catalogue with globally unique exact aliases."""

    version: Literal[1]
    entries: tuple[CatalogueEntry, ...]

    @model_validator(mode='after')
    def unique_aliases(self) -> 'CatalogueDocument':
        """Reject conflicting model identifiers instead of choosing one."""
        seen: set[str] = set()
        for entry in self.entries:
            for alias in (entry.model, *entry.aliases):
                if not alias or alias in seen:
                    raise ValueError(f'Duplicate or empty catalogue alias: {alias!r}')
                seen.add(alias)
        return self


class CatalogueMatch(CatalogueValue):
    """An exact lookup result with provenance age visible to the caller."""

    status: Literal['Complete', 'Unknown']
    requested_model: str
    entry: CatalogueEntry | None = None
    reason: str
    content_digest: str | None = None
    oldest_verified_date: date | None = None
    provenance_stale: bool | None = None


class InMemoryCatalogue:
    """Validated catalogue adapter for explicit, immutable source records."""

    def __init__(
        self, document: CatalogueDocument | dict[str, Any], *, as_of: date | None = None
    ) -> None:
        """Validate all entries and aliases before serving any lookup."""
        self.document = CatalogueDocument.model_validate(document)
        self.as_of = as_of or date.today()
        self.unavailable = False
        self.content_digest = sha256(self.document.model_dump_json().encode()).hexdigest()
        self._entries = {
            alias: entry
            for entry in self.document.entries
            for alias in (entry.model, *entry.aliases)
        }

    def lookup(self, model: str) -> CatalogueMatch:
        """Match only an exact vetted model or alias, with no fuzzy fallback."""
        entry = self._entries.get(model)
        dates = tuple(source.verified_date for source in entry.provenance) if entry else ()
        oldest = min(dates) if dates else None
        return CatalogueMatch(
            status='Complete' if entry else 'Unknown',
            requested_model=model,
            entry=entry,
            reason=(
                'CATALOGUE_UNAVAILABLE'
                if self.unavailable
                else 'EXACT_CATALOGUE_MODEL'
                if entry
                else 'MODEL_NOT_IN_CATALOGUE'
            ),
            content_digest=self.content_digest,
            oldest_verified_date=oldest,
            provenance_stale=(self.as_of - oldest).days > 365 if oldest else None,
        )


class BundledCatalogue(InMemoryCatalogue):
    """Load versioned package data without network access or a working directory."""

    def __init__(
        self, resource_name: str = 'ap-capabilities.v1.yaml', *, as_of: date | None = None
    ) -> None:
        """Read and validate the bundled YAML catalogue."""
        resource = files('unifi_mapper.diagnostics.ap_room').joinpath('data', resource_name)
        try:
            document = yaml.safe_load(resource.read_text(encoding='utf-8'))
        except FileNotFoundError:
            super().__init__({'version': 1, 'entries': []}, as_of=as_of)
            self.unavailable = True
            return
        super().__init__(document, as_of=as_of)
