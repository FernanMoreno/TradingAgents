"""Event analyses share Spec 031 units and preserve the remaining daily plan."""

from datetime import datetime, timezone

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.budget import (
    daily_plan_reserve_remaining,
    event_budget_decision,
    new_york_session_date,
    usage_by_day,
)
from tradingagents.execution.reanalysis import admit_event_job, record_event_budget_notice
from tradingagents.execution.store import ExecutionStore


def test_analysis_accounting_uses_the_new_york_session_across_utc_midnight():
    before_midnight = datetime(2026, 10, 8, 3, 30, tzinfo=timezone.utc).timestamp()
    after_midnight = datetime(2026, 10, 8, 4, 30, tzinfo=timezone.utc).timestamp()

    assert new_york_session_date(before_midnight) == "2026-10-07"
    assert new_york_session_date(after_midnight) == "2026-10-08"
    assert [row["date"] for row in usage_by_day([
        {"type": "analysis_started", "at": before_midnight, "payload": {}},
        {"type": "analysis_started", "at": after_midnight, "payload": {}},
    ])] == ["2026-10-07", "2026-10-08"]


def test_daily_reserve_counts_unstarted_plan_votes_and_reduces_as_daily_analysis_starts():
    events = [
        {"type": "analysis_started", "at": datetime(2026, 10, 8, 14, 0,
                                                         tzinfo=timezone.utc).timestamp(),
         "payload": {"origin": "daily", "run_id": "exec-2026-10-08", "ticker": "AAPL"}},
        {"type": "analysis_started", "at": datetime(2026, 10, 8, 14, 1,
                                                         tzinfo=timezone.utc).timestamp(),
         "payload": {"origin": "daily", "run_id": "exec-2026-10-08", "ticker": "AAPL"}},
        {"type": "analysis_started", "at": datetime(2026, 10, 8, 14, 2,
                                                         tzinfo=timezone.utc).timestamp(),
         "payload": {"origin": "event", "run_id": "exec-2026-10-08", "ticker": "MSFT"}},
    ]

    reserve = daily_plan_reserve_remaining(
        events, "2026-10-08", ["AAPL", "MSFT"], vote_runs=3,
        run_id="exec-2026-10-08",
    )
    assert reserve == 4  # one AAPL vote remains; all three MSFT daily votes remain


def test_event_admission_requires_full_votes_after_daily_reserve():
    assert event_budget_decision(
        cap=10, used_analyses=3, vote_runs=3, daily_reserve_remaining=5,
        event_jobs_started=0, max_event_jobs=3,
    ) == (False, "daily_plan_reserved")
    assert event_budget_decision(
        cap=10, used_analyses=8, vote_runs=3, daily_reserve_remaining=0,
        event_jobs_started=0, max_event_jobs=3,
    ) == (False, "daily_cap")
    assert event_budget_decision(
        cap=10, used_analyses=3, vote_runs=3, daily_reserve_remaining=2,
        event_jobs_started=3, max_event_jobs=3,
    ) == (False, "event_job_cap")
    assert event_budget_decision(
        cap=10, used_analyses=3, vote_runs=3, daily_reserve_remaining=4,
        event_jobs_started=0, max_event_jobs=3,
    ) == (True, None)


def test_cap_notice_attempt_is_once_per_session_and_delivery_failure_is_nonfatal(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    delivered = []

    def broken(message):
        delivered.append(message)
        raise RuntimeError("fake notifier failure")

    first = record_event_budget_notice(
        store, audit, account_key="acct", mode="paper", session_date="2026-10-08",
        at=100, reason="daily_cap", event_jobs_used=3, global_cap=24,
        reserved_analyses=6, notify=broken,
    )
    second = record_event_budget_notice(
        store, audit, account_key="acct", mode="paper", session_date="2026-10-08",
        at=101, reason="daily_cap", event_jobs_used=3, global_cap=24,
        reserved_analyses=6, notify=broken,
    )

    assert first is True and second is False
    assert len(delivered) == 1
    events = audit.events()
    assert sum(event["type"] == "event_reanalysis_budget_notice" for event in events) == 1
    assert sum(event["type"] == "event_reanalysis_budget_notice_delivery_failed"
               for event in events) == 1


def test_event_admission_keeps_queued_job_when_daily_plan_reserve_fills_the_cap(tmp_path):
    import time

    config_data = {
        "limits": {"allocated_capital": 10000, "max_position_pct": 10,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 2,
                   "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL", "MSFT"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1}, "vote_runs": 3, "vote_quorum": 2,
        "budget": {"max_analyses_per_day": 8},
        "watch": {"enabled": True, "max_quote_age_seconds": 60,
                  "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                  "event_reanalysis": {"enabled": True}},
    }
    from tradingagents.execution.config import ExecutionConfig

    config = ExecutionConfig.model_validate(config_data)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    session = new_york_session_date(now)
    daily_run_id = "exec-2026-10-07"
    audit.append("run_plan", {
        "run_id": daily_run_id, "session_date": session,
        "order": ["AAPL", "MSFT"], "skipped": [],
    })
    audit.append("analysis_started", {
        "run_id": daily_run_id, "origin": "daily", "ticker": "AAPL",
    })
    notices = []

    admitted, reason, reserve = admit_event_job(
        config, store, audit, account_key="acct", mode="paper", session_date=session,
        run_id=f"exec-{session}", plan_order=["AAPL", "MSFT"], now=now,
        notify=notices.append,
    )

    assert (admitted, reason, reserve) == (False, "daily_plan_reserved", 5)
    assert len(notices) == 1
    assert any(event["type"] == "event_reanalysis_budget_notice" for event in audit.events())
