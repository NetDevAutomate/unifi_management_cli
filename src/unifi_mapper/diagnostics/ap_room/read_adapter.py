"""A single guarded worker read and an injectable production clock."""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.core.utils.redact import redact_text
from unifi_mapper.core.utils.workers import run_blocking
from unifi_mapper.diagnostics import port_diagnostics_tools
from unifi_mapper.diagnostics.ap_room.evidence import ControllerQuery, FrozenJSON, SourcePage
from unifi_mapper.diagnostics.ap_room.ports import AuditClock


class SystemAuditClock:
    """Use monotonic time for scheduling and UTC for observed metadata."""

    def utc_now(self) -> datetime:
        """Return the current UTC wall time."""
        return datetime.now(UTC)

    def monotonic(self) -> float:
        """Return monotonic scheduling time."""
        return time.monotonic()

    async def sleep_until(self, deadline: float) -> None:
        """Wait cancellably without occupying a worker slot."""
        await asyncio.sleep(max(0.0, deadline - self.monotonic()))


class GuardedControllerReader:
    """Return one owned source response; never loop or sleep inside a worker.

    A deadline ends the caller's wait in the auditor. An admitted shared-session
    refresh/replay can finish later and retains its process worker permit.
    """

    def __init__(self, clock: AuditClock | None = None, timeout: float = 10.0) -> None:
        """Keep clock and per-attempt timeout local to this reader."""
        self.clock = clock or SystemAuditClock()
        self.timeout = timeout

    async def read(self, query: ControllerQuery, deadline: float) -> SourcePage:
        """Read through the shared transport and preserve structured outcomes."""
        started = self.clock.utc_now()
        mono = self.clock.monotonic()
        remaining = deadline - mono
        if remaining <= 0:
            raise TimeoutError('audit deadline expired before query admission')
        # The injected clock can have a different epoch from the worker's clock.
        worker_deadline = time.monotonic() + remaining
        raw: dict[str, Any]
        async with asyncio.timeout(remaining):
            raw = await run_blocking(
                port_diagnostics_tools.read_controller_query,
                query.namespace,
                query.path,
                method=query.method,
                parameters=query.parameters.to_dict(),
                timeout=min(self.timeout, remaining),
                deadline=worker_deadline,
            )
        if raw.get('http_status') == 401:
            raise ToolError(
                message='Controller authentication failed after the allowed refresh',
                error_code=ErrorCodes.AUTHENTICATION_FAILED,
            )
        payload = raw.get('data')
        ok = raw.get('ok', False)
        error = raw.get('error')
        if ok and not isinstance(payload, (dict, list)):
            ok, error = False, 'controller returned a malformed JSON envelope'
        if isinstance(payload, list):
            payload = {'data': payload}
        elif not isinstance(payload, dict):
            payload = {}
        return SourcePage(
            source_id=query.source_id,
            site=raw.get('site'),
            kind=query.namespace,
            path=raw.get('path', query.path),
            status='Complete' if ok else 'Unknown',
            http_status=raw.get('http_status'),
            started_at=started,
            ended_at=self.clock.utc_now(),
            started_monotonic=mono,
            ended_monotonic=self.clock.monotonic(),
            payload=FrozenJSON(payload),
            error=redact_text(error) if error else None,
        )
