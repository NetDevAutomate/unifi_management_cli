"""Pure owner freshness checks, independent of radio or port table contents."""

from collections.abc import Mapping
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Literal
from unifi_mapper.diagnostics.ap_room.request import (
    AuditPolicy,
    FrozenModel,
    UTCDateTime,
    utc_datetime,
)


class FreshnessAssessment(FrozenModel):
    """A timestamp's validity relative to the response that carried it."""

    validity: Literal['Valid', 'Unknown'] = 'Unknown'
    reason: str
    observed_at: UTCDateTime | None = None
    age_seconds: float | None = None


def evaluate_freshness(
    owner: Mapping[str, Any], received_at: datetime, policy: AuditPolicy
) -> FreshnessAssessment:
    """Assess a controller owner's own observation time."""
    received_at = utc_datetime(received_at)
    state = owner.get('state')
    if state is None:
        return FreshnessAssessment(reason='owner_state_unknown')
    if isinstance(state, bool) or state != 1:
        return FreshnessAssessment(reason='owner_offline')
    observed_at = observation_time(owner.get('last_seen'))
    if observed_at is None:
        return FreshnessAssessment(reason='owner_observation_missing')
    age = (received_at - observed_at).total_seconds()
    reason = 'fresh_owner_observation'
    if age < -policy.future_skew_seconds:
        reason = 'owner_observation_future'
    elif age > policy.freshness_seconds:
        reason = 'owner_observation_stale'
    return FreshnessAssessment(
        validity='Valid' if reason == 'fresh_owner_observation' else 'Unknown',
        reason=reason,
        observed_at=observed_at,
        age_seconds=age,
    )


def observation_time(value: object) -> datetime | None:
    """Parse an explicit UTC or epoch timestamp without accepting numeric booleans."""
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, datetime):
            return utc_datetime(value)
        if isinstance(value, str):
            if value.isascii() and value.isdecimal():
                value = int(value)
            else:
                return utc_datetime(datetime.fromisoformat(value.replace('Z', '+00:00')))
        if isinstance(value, (int, float)) and isfinite(value) and value >= 0:
            return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None
