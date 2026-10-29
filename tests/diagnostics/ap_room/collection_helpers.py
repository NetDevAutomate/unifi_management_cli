"""Synthetic responses with a deterministic audit clock and strict reply sequences."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from unifi_mapper.diagnostics.ap_room.evidence import SourcePage


AP = '02:00:00:00:01:01'
SWITCH = '02:00:00:00:02:01'
CLIENT = '02:00:00:00:03:01'
EPOCH = 1793275200


def inventory(**changes: Any) -> list[dict[str, Any]]:
    """Return independent documentation-only device records."""
    return [
        {
            'name': 'AP A',
            'mac': AP,
            'type': 'uap',
            'model': 'U6-Pro',
            'state': 1,
            'last_seen': EPOCH,
            'uptime': 1000,
            **changes,
        }
    ]


class ManualClock:
    """Advance only for explicit reader delays or scheduler waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def utc_now(self) -> datetime:
        return datetime.fromtimestamp(EPOCH + self.now, UTC)

    def monotonic(self) -> float:
        return self.now

    async def sleep_until(self, when: float) -> None:
        self.sleeps.append(when)
        self.now = max(self.now, when)


class ScriptedReader:
    """Return bounded routes; unknown optional routes are valid empty sources."""

    site = 'default'

    def __init__(self, clock: ManualClock, routes: dict[str, list[Any]] | None = None) -> None:
        self.clock = clock
        self.routes = routes or {'stat/device': [{'data': inventory()}]}
        self.indices: defaultdict[str, int] = defaultdict(int)
        self.calls: list[tuple[Any, float, float]] = []

    async def read(self, query: Any, deadline: float) -> SourcePage:
        started = self.clock.utc_now()
        mono = self.clock.now
        self.calls.append((query, mono, deadline))
        route = self.routes.get(query.path)
        if route is None:
            reply = {'data': []}
        else:
            index = self.indices[query.path]
            assert index < len(route), f'unexpected extra read: {query.path}'
            self.indices[query.path] += 1
            reply = route[index]
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = await reply(query)
        reply = dict(reply)
        self.clock.now += reply.pop('_delay', 0)
        status = reply.pop('_status', 'Complete')
        http = reply.pop('_http', 200)
        error = reply.pop('_error', None)
        site = reply.pop('_site', None)
        return SourcePage(
            source_id=query.source_id,
            site=site,
            kind=query.namespace,
            path=query.path,
            started_at=started,
            ended_at=self.clock.utc_now(),
            started_monotonic=mono,
            ended_monotonic=self.clock.now,
            status=status,
            http_status=http,
            error=error,
            payload=reply,
        )


def source(evidence: Any, source_id: str) -> Any:
    """Select one actual public source summary without computing any result."""
    return next(item for item in evidence.sources if item.id == source_id)
