"""Public auditor behavior over a deterministic reader seam."""

from datetime import UTC, datetime
from unifi_mapper.diagnostics.ap_room.evidence import SourcePage
from unifi_mapper.diagnostics.ap_room.request import AuditRequest


class Clock:
    def __init__(self):
        self.now = 0.0

    def utc_now(self):
        return datetime.fromtimestamp(1793275200 + self.now, UTC)

    def monotonic(self):
        return self.now

    async def sleep_until(self, when):
        self.now = max(self.now, when)


class Reader:
    site = 'default'

    def __init__(self, clock):
        self.clock = clock
        self.calls = []

    async def read(self, query, deadline):
        self.calls.append(query)
        ap = {
            'name': 'AP A',
            'mac': '02:00:00:00:01:01',
            'type': 'uap',
            'model': 'U6-Pro',
            'state': 1,
            'last_seen': 1793275200,
            'uptime': 1000,
        }
        payload = {'data': [ap] if query.path == 'stat/device' else []}
        return SourcePage(
            source_id=query.source_id,
            path=query.path,
            started_at=self.clock.utc_now(),
            ended_at=self.clock.utc_now(),
            started_monotonic=self.clock.now,
            ended_monotonic=self.clock.now,
            payload=payload,
        )


async def test_snapshot_has_pinned_identity_and_disabled_optional_paths():
    from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor

    clock = Clock()
    reader = Reader(clock)
    report = await APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap='AP A'))
    assert report.target.mac == '02:00:00:00:01:01'
    assert report.sampling.status == 'NotRequested'
    assert report.comparison is None
    assert report.capture.accepted_device_snapshots == 1
    assert report.to_json_dict() == report.model_dump(mode='json')
    assert sum(q.path == 'stat/device' for q in reader.calls) == 1
