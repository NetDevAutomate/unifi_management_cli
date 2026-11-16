"""Translate controller fixtures; no expected-result logic belongs here."""

import json
from datetime import datetime, timezone
from pathlib import Path
from unifi_mapper.diagnostics.ap_room.evidence import DeviceSnapshot
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy


DATA_PATH = Path(__file__).parents[3] / 'docs/superpowers/plans/ap-room-audit/sampling-cases.json'


def sampling_case(case_id):
    return next(
        case for case in json.loads(DATA_PATH.read_text())['cases'] if case['id'] == case_id
    )


def snapshot(row):
    completed = row['request_completed_monotonic']
    received = row['received_epoch']
    started = row['request_started_monotonic']
    return DeviceSnapshot(
        id=row['id'],
        site=row['site'],
        requested_at=datetime.fromtimestamp(received - completed + started, timezone.utc),
        received_at=datetime.fromtimestamp(received, timezone.utc),
        requested_monotonic=started,
        received_monotonic=completed,
        devices=tuple(row['devices']),
    )


def sampling_input(case_id):
    case = sampling_case(case_id)
    data = case['input']
    policy = AuditPolicy(
        freshness_seconds=data['policy']['freshness_limit_seconds'],
        future_skew_seconds=data['policy']['future_timestamp_tolerance_seconds'],
    )
    return tuple(snapshot(row) for row in data['snapshots']), data['selector'], policy


def evaluate_sampling_case(case_id):
    from unifi_mapper.diagnostics.ap_room.sampling import SampleEvaluator

    snapshots, target, policy = sampling_input(case_id)
    return SampleEvaluator(policy).evaluate(snapshots[0], snapshots[1], target)


def metric(result, name, *, owner=None, bssid=None):
    matches = [
        value
        for value in result.metrics
        if value.name == name
        and (owner is None or value.subject.owner_mac == owner)
        and (bssid is None or value.subject.bssid == bssid)
    ]
    assert len(matches) == 1, f'{name}: expected one match, got {len(matches)}'
    return matches[0]
