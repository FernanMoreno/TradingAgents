"""Durable daily tasks, bounded retries, and incident transition identity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from tradingagents.supervisor.schedule import ScheduledTask, next_daily_occurrence
from tradingagents.supervisor.store import SupervisorStore


def _task(**overrides):
    values = {
        "task_id": "daily-review",
        "local_time": "09:00",
        "timezone": "Europe/Madrid",
        "enabled": True,
        "max_attempts": 2,
        "max_duration_seconds": 60,
        "misfire_grace_seconds": 300,
        "destination_ref": "local_summary",
    }
    values.update(overrides)
    return ScheduledTask(**values)


def test_daily_task_claim_survives_restart_and_same_incident_is_deduplicated(tmp_path):
    path = tmp_path / "supervisor.db"
    store = SupervisorStore(path)
    registered_at = datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc)
    store.register_task(_task(), now=registered_at)
    due_at = datetime(2026, 10, 7, 7, 0, 30, tzinfo=timezone.utc)

    claim = store.claim_due_task("daily-review", now=due_at)

    assert claim is not None
    assert claim.attempt == 1
    assert claim.scheduled_for == datetime(2026, 10, 7, 7, 0, tzinfo=timezone.utc)
    restarted = SupervisorStore(path)
    assert restarted.claim_due_task("daily-review", now=due_at) is None
    restarted.finish_task_attempt(claim.attempt_id, "completed", finished_at=due_at)
    assert restarted.claim_due_task("daily-review", now=due_at) is None

    first = restarted.record_incident(
        account_ref="0123456789abcdef",
        mode="paper",
        source_type="watch",
        subject="ticker_loss:AAPL",
        state="active",
        now=due_at,
    )
    repeated = restarted.record_incident(
        account_ref="0123456789abcdef",
        mode="paper",
        source_type="watch",
        subject="ticker_loss:AAPL",
        state="active",
        now=datetime(2026, 10, 8, 7, 0, tzinfo=timezone.utc),
    )
    resolved = restarted.record_incident(
        account_ref="0123456789abcdef",
        mode="paper",
        source_type="watch",
        subject="ticker_loss:AAPL",
        state="resolved",
        now=datetime(2026, 10, 8, 7, 1, tzinfo=timezone.utc),
    )

    assert first.changed is True and first.version == 1
    assert repeated.changed is False and repeated.event_ref == first.event_ref
    assert resolved.changed is True and resolved.version == 2
    assert resolved.event_ref != first.event_ref


def test_retry_is_bounded_and_unknown_attempt_is_never_retried(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    due = datetime(2026, 10, 7, 7, 0, tzinfo=timezone.utc)
    store.register_task(_task(), now=datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc))

    first = store.claim_due_task("daily-review", now=due)
    assert first is not None and first.attempt == 1
    store.finish_task_attempt(first.attempt_id, "failed", finished_at=due)
    assert store.claim_due_task("daily-review", now=due) is None

    retry_at = datetime(2026, 10, 7, 7, 1, tzinfo=timezone.utc)
    second = store.claim_due_task("daily-review", now=retry_at)
    assert second is not None and second.attempt == 2
    store.finish_task_attempt(second.attempt_id, "failed", finished_at=retry_at)
    assert (
        store.claim_due_task("daily-review", now=datetime(2026, 10, 7, 7, 5, tzinfo=timezone.utc))
        is None
    )

    unknown_store = SupervisorStore(tmp_path / "unknown.db")
    unknown_store.register_task(_task(), now=datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc))
    unknown = unknown_store.claim_due_task("daily-review", now=due)
    assert unknown is not None
    unknown_store.finish_task_attempt(unknown.attempt_id, "unknown", finished_at=due)
    assert unknown_store.claim_due_task("daily-review", now=retry_at) is None


def test_missed_run_advances_without_unbounded_catch_up(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    store.register_task(
        _task(misfire_grace_seconds=600),
        now=datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc),
    )
    missed_at = datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)

    assert store.claim_due_task("daily-review", now=missed_at) is None
    assert store.claim_due_task("daily-review", now=missed_at) is None
    assert store.task_status("daily-review")["next_due_at"] == datetime(
        2026, 10, 8, 7, 0, tzinfo=timezone.utc
    )


def test_concurrent_timer_fires_create_only_one_live_claim(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    store.register_task(_task(), now=datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc))
    now = datetime(2026, 10, 7, 7, 0, tzinfo=timezone.utc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: store.claim_due_task("daily-review", now=now), range(8)))

    actual = [claim for claim in claims if claim is not None]
    assert len(actual) == 1
    assert actual[0].attempt == 1


def test_expired_lease_becomes_unknown_and_is_not_retried(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    due = datetime(2026, 10, 7, 7, 0, tzinfo=timezone.utc)
    store.register_task(
        _task(max_duration_seconds=60),
        now=datetime(2026, 10, 7, 6, 59, tzinfo=timezone.utc),
    )

    claim = store.claim_due_task("daily-review", now=due)
    assert claim is not None
    assert store.claim_due_task("daily-review", now=claim.lease_until) is None
    assert store.task_status("daily-review")["last_status"] == "unknown"
    assert (
        store.claim_due_task("daily-review", now=datetime(2026, 10, 7, 7, 5, tzinfo=timezone.utc))
        is None
    )


def test_daily_calendar_handles_dst_gap_and_repeated_wall_time_once():
    spring = next_daily_occurrence(
        "02:30",
        "Europe/Madrid",
        after=datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc),
    )
    autumn_first = next_daily_occurrence(
        "02:30",
        "Europe/Madrid",
        after=datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc),
    )
    autumn_next = next_daily_occurrence(
        "02:30",
        "Europe/Madrid",
        after=autumn_first,
    )

    assert spring == datetime(2026, 3, 30, 0, 30, tzinfo=timezone.utc)
    assert autumn_first == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)
    assert autumn_next == datetime(2026, 10, 26, 1, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", ["../../secret", "http://example.invalid", ""])
def test_task_destination_is_a_name_not_a_path_or_url(value):
    with pytest.raises(ValueError):
        _task(destination_ref=value)
