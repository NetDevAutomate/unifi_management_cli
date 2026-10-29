import pytest
from datetime import datetime, timezone
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy


def test_online_owner_is_fresh_without_a_port_table():
    from unifi_mapper.diagnostics.ap_room.freshness import evaluate_freshness

    result = evaluate_freshness(
        {'state': 1, 'last_seen': 1793275200, 'uptime': 5000},
        datetime.fromtimestamp(1793275202, timezone.utc),
        AuditPolicy(),
    )
    assert result.validity == 'Valid'
    assert result.age_seconds == 2
    assert result.observed_at == datetime.fromtimestamp(1793275200, timezone.utc)


@pytest.mark.parametrize(
    ('owner', 'reason'),
    [
        ({'state': 0, 'last_seen': 1793275200}, 'owner_offline'),
        ({'state': 1}, 'owner_observation_missing'),
        ({'state': 1, 'last_seen': 1793275019}, 'owner_observation_stale'),
        ({'state': 1, 'last_seen': 1793275206}, 'owner_observation_future'),
        ({'state': 1, 'last_seen': True}, 'owner_observation_missing'),
        ({'state': 1, 'last_seen': float('nan')}, 'owner_observation_missing'),
        ({'state': 1, 'last_seen': 'not a timestamp'}, 'owner_observation_missing'),
        ({'last_seen': 1793275200}, 'owner_state_unknown'),
    ],
)
def test_unusable_owner_observations_remain_unknown(owner, reason):
    from unifi_mapper.diagnostics.ap_room.freshness import evaluate_freshness

    result = evaluate_freshness(
        owner, datetime.fromtimestamp(1793275200, timezone.utc), AuditPolicy()
    )
    assert result.validity == 'Unknown'
    assert result.reason == reason
