"""Validated daily task policy and timezone-aware schedule calculations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DESTINATION_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOCAL_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class ScheduledTask:
    """A local daily review; arbitrary prompt text and external destinations are excluded."""

    task_id: str
    local_time: str
    timezone: str
    enabled: bool = False
    max_attempts: int = 2
    max_duration_seconds: int = 300
    misfire_grace_seconds: int = 300
    destination_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or _TASK_ID.fullmatch(self.task_id) is None:
            raise ValueError("task_id_invalid")
        if not isinstance(self.local_time, str) or _LOCAL_TIME.fullmatch(self.local_time) is None:
            raise ValueError("local_time_invalid")
        if not isinstance(self.timezone, str) or len(self.timezone) > 64:
            raise ValueError("timezone_invalid")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone_invalid") from None
        if type(self.enabled) is not bool:
            raise ValueError("enabled_invalid")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("max_attempts_invalid")
        if type(self.max_duration_seconds) is not int or not 1 <= self.max_duration_seconds <= 3600:
            raise ValueError("max_duration_invalid")
        if (
            type(self.misfire_grace_seconds) is not int
            or not 0 <= self.misfire_grace_seconds <= 7200
        ):
            raise ValueError("misfire_grace_invalid")
        if self.destination_ref is not None and (
            not isinstance(self.destination_ref, str)
            or _DESTINATION_REF.fullmatch(self.destination_ref) is None
        ):
            raise ValueError("destination_ref_invalid")


@dataclass(frozen=True)
class TaskClaim:
    attempt_id: str
    occurrence_id: str
    task_id: str
    scheduled_for: datetime
    attempt: int
    lease_until: datetime


@dataclass(frozen=True)
class IncidentTransition:
    incident_ref: str
    event_ref: str
    version: int
    changed: bool
    state_digest: str


def next_daily_occurrence(local_time: str, timezone_name: str, *, after: datetime) -> datetime:
    """Return the next representable local daily time after an aware instant.

    Nonexistent wall times during the spring DST gap are skipped for that day.
    Ambiguous wall times during the autumn fold use the earlier occurrence only.
    """
    if not isinstance(local_time, str) or _LOCAL_TIME.fullmatch(local_time) is None:
        raise ValueError("local_time_invalid")
    if after.tzinfo is None:
        raise ValueError("timestamp_must_be_aware")
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("timezone_invalid") from None

    requested = after.astimezone(UTC)
    wall_time = time.fromisoformat(local_time)
    local_date: date = requested.astimezone(zone).date()
    for day_offset in range(0, 370):
        candidate_date = local_date + timedelta(days=day_offset)
        naive = datetime.combine(candidate_date, wall_time)
        candidate = naive.replace(tzinfo=zone, fold=0)
        round_trip = candidate.astimezone(UTC).astimezone(zone)
        if round_trip.replace(tzinfo=None) != naive:
            continue
        candidate_utc = candidate.astimezone(UTC)
        if candidate_utc > requested:
            return candidate_utc
    raise ValueError("next_occurrence_unavailable")
