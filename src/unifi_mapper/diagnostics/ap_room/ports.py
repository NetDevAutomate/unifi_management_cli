"""The three injected boundaries used by an AP room auditor."""

from datetime import datetime
from typing import TYPE_CHECKING, Protocol
from unifi_mapper.diagnostics.ap_room.evidence import ControllerQuery, SourcePage


if TYPE_CHECKING:
    from unifi_mapper.diagnostics.ap_room.catalogue import CatalogueMatch


class ControllerReadPort(Protocol):
    """Read one controller query under an absolute monotonic deadline."""

    async def read(self, query: ControllerQuery, deadline: float) -> SourcePage:
        """Perform one bounded logical read without admitting a write."""
        ...


class AuditClock(Protocol):
    """Inject wall time, monotonic time and cancellable scheduling."""

    def utc_now(self) -> datetime:
        """Return an aware UTC timestamp."""
        ...

    def monotonic(self) -> float:
        """Return the clock's monotonic seconds."""
        ...

    async def sleep_until(self, deadline: float) -> None:
        """Wait until an absolute monotonic time or caller cancellation."""
        ...


class CapabilityCatalogue(Protocol):
    """Look up one exact model in a vetted, dated hardware catalogue."""

    def lookup(self, model: str) -> 'CatalogueMatch':
        """Return a supported or explicitly unknown model match."""
        ...
