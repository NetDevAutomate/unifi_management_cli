"""A complete sampled comparison through the real public auditor."""

import json
from pathlib import Path
from tests.diagnostics.ap_room.test_service import Clock
from unifi_mapper.diagnostics.ap_room.evidence import SourcePage
from unifi_mapper.diagnostics.ap_room.request import AuditRequest
from unifi_mapper.diagnostics.ap_room.service import APRoomAuditor


class AuditReader:
    site = 'default'

    def __init__(self, clock):
        self.clock, self.calls, self.device_reads = clock, [], 0
        path = (
            Path(__file__).parents[3] / 'docs/superpowers/plans/ap-room-audit/sampling-cases.json'
        )
        case = json.loads(path.read_text())['cases'][0]
        self.snapshots = [x['devices'] for x in case['input']['snapshots']]
        for snapshot in self.snapshots:
            snapshot[0]['model'] = 'UAP6MP'

    async def read(self, query, deadline):
        self.calls.append(query)
        data = []
        if query.path == 'stat/device':
            data = self.snapshots[min(self.device_reads, 1)]
            self.device_reads += 1
        elif query.path == 'stat/sta':
            data = [
                {
                    'mac': '02:00:00:00:21:01',
                    'ap_mac': '02:00:00:00:01:99',
                    'radio': '6e',
                    'radio_proto': 'be',
                    'is_wired': False,
                    'last_seen': 1793275200,
                }
            ]
        elif query.path == 'stat/event':
            data = [
                {
                    'key': 'EVT_WU_Connected',
                    '_id': 'visit-1',
                    'time': 1793275190,
                    'ap': '02:00:00:00:01:01',
                    'user': '02:00:00:00:21:01',
                    'radio': 'na',
                }
            ]
        elif query.path == 'stat/sysinfo':
            data = [{'version': '10.0.0'}]
        return SourcePage(
            source_id=query.source_id,
            path=query.path,
            started_at=self.clock.utc_now(),
            ended_at=self.clock.utc_now(),
            started_monotonic=self.clock.monotonic(),
            ended_monotonic=self.clock.monotonic(),
            payload={'data': data},
        )


async def test_full_sampled_upgrade_preserves_measurements_and_uncertainty():
    clock = Clock()
    reader = AuditReader(clock)
    report = await APRoomAuditor(reader=reader, clock=clock).run(
        AuditRequest(ap='AP A', sample_seconds=100, compare_model='U7-Pro')
    )
    assert reader.device_reads == 2
    assert report.capture.accepted_device_snapshots == 2
    ratio = next(m for m in report.sampling.metrics if m.name == 'retry_attempt_ratio_percent')
    assert ratio.value == 2.0
    assert report.comparison.candidate_model == 'U7-Pro'
    assert report.comparison.facts['ethernet_max_mbps']['current'] == 1000
    assert {g.goal for g in report.comparison.goals} == {
        'speed',
        'coverage',
        'reliability',
        'value',
    }
    assert any(r.status == 'Unknown' for r in report.comparison.requirements)
    assert report.model_dump(mode='json') == report.to_json_dict()
    assert 'predicted_throughput_gain' not in report.comparison.model_dump()


async def test_unknown_candidate_keeps_target_and_sampling_evidence():
    clock = Clock()
    reader = AuditReader(clock)
    report = await APRoomAuditor(reader=reader, clock=clock).run(
        AuditRequest(ap='AP A', sample_seconds=100, compare_model='U7-Imaginary')
    )
    assert report.target.mac == '02:00:00:00:01:01'
    assert report.sampling.metrics
    assert report.comparison.status == 'Unknown'


async def test_busy_change_history_keeps_a_bounded_valid_audit():
    class BusyReader(AuditReader):
        async def read(self, query, deadline):
            if query.path == 'stat/event':
                self.calls.append(query)
                start = query.parameters.get('_start', 0)
                limit = query.parameters.get('_limit', 100)
                events = [
                    {
                        '_id': f'change-{n}',
                        'key': 'DEVICE_CONFIG_CHANGED',
                        'time': 1793275100 + n / 1000,
                        'mac': '02:00:00:00:01:01',
                    }
                    for n in range(start, min(start + limit, 2000))
                ]
                return SourcePage(
                    source_id=query.source_id,
                    path=query.path,
                    started_at=self.clock.utc_now(),
                    ended_at=self.clock.utc_now(),
                    started_monotonic=self.clock.monotonic(),
                    ended_monotonic=self.clock.monotonic(),
                    payload={'data': events},
                )
            return await super().read(query, deadline)

    clock = Clock()
    report = await APRoomAuditor(reader=BusyReader(clock), clock=clock).run(
        AuditRequest(ap='AP A')
    )
    finding = next(f for f in report.findings if f.code == 'RECENT_CONFIGURATION_CHANGE')
    assert 0 < len(finding.evidence_refs) <= 2
    assert report.truncation.encoded_bytes <= 512 * 1024
    assert report.truncation.evidence_omitted > 0
