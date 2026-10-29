"""Deadline/cancellation integration with the actual bounded worker bridge."""

import asyncio
import pytest
import threading
import time
from unifi_mapper.core.utils.workers import configure_worker_budget
from unifi_mapper.diagnostics import port_diagnostics_tools as tools
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, AuditRequest
from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor


async def test_internal_deadline_keeps_frozen_report_after_late_worker(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    budget = configure_worker_budget(4)

    def reply(namespace, suffix, **kwargs):
        calls.append(suffix)
        if suffix == 'stat/device':
            data = [
                {
                    'mac': '02:00:00:00:01:01',
                    'name': 'AP A',
                    'model': 'U6-Pro',
                    'type': 'uap',
                    'state': 1,
                    'last_seen': int(time.time()),
                    'uptime': 1000,
                }
            ]
        else:
            entered.set()
            release.wait(timeout=2)
            data = [{'name': 'late data must not appear'}]
        return {
            'site': 'default',
            'path': suffix,
            'ok': True,
            'http_status': 200,
            'data': data,
            'error': None,
        }

    monkeypatch.setattr(tools, 'read_controller_query', reply)
    auditor = APRoomAuditor(
        policy=AuditPolicy(snapshot_budget_seconds=0.1, finalization_seconds=0)
    )
    try:
        report = await auditor.run(AuditRequest(ap='AP A'))
        before = report.to_json_dict()
        assert entered.is_set()
        assert report.execution == 'deadline'
        assert report.capture.accepted_device_snapshots == 1
        assert any(s.stop_reason == 'deadline' for s in report.sources)
        assert budget.borrowed == 1
        call_count = len(calls)
    finally:
        release.set()
    for _ in range(100):
        if budget.borrowed == 0:
            break
        await asyncio.sleep(0.001)
    assert budget.borrowed == 0
    assert report.to_json_dict() == before
    assert len(calls) == call_count


async def test_external_cancellation_during_sample_wait_propagates():
    from tests.diagnostics.ap_room.test_service import Clock, Reader

    class WaitingClock(Clock):
        def __init__(self):
            super().__init__()
            self.waiting = asyncio.Event()

        async def sleep_until(self, deadline):
            self.waiting.set()
            await asyncio.Event().wait()

    clock = WaitingClock()
    reader = Reader(clock)
    task = asyncio.create_task(
        APRoomAuditor(reader=reader, clock=clock).run(AuditRequest(ap='AP A', sample_seconds=100))
    )
    await asyncio.wait_for(clock.waiting.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sum(q.path == 'stat/device' for q in reader.calls) == 1
