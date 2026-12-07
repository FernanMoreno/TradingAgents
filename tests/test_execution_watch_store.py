"""Durable, account-scoped state used by the deterministic execution watch."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tradingagents.execution.store import ExecutionStore


def test_watch_state_is_scoped_and_survives_store_reopen(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    store.record_watch_pass("acct-a", "paper", "2026-10-07", at=10.0,
                            last_data_age_seconds=1.5)

    reopened = ExecutionStore(path)
    assert reopened.watch_state("acct-a", "paper") == {
        "account_key": "acct-a",
        "mode": "paper",
        "last_pass_at": 10.0,
        "last_data_age_seconds": 1.5,
        "consecutive_failures": 0,
        "notified_failures": 0,
        "session_date": "2026-10-07",
        "failure_reason": None,
    }
    assert reopened.watch_state("acct-b", "paper") is None
    assert reopened.watch_state("acct-a", "live") is None


def test_ticker_conditions_are_session_scoped_but_market_conditions_persist(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.set_watch_condition(
        "acct-a", "paper", "ticker_loss:AAPL", True, observed_at=10,
        session_date="2026-10-07", threshold=8, value=-9, reason="position_loss")
    assert store.set_watch_condition(
        "acct-a", "paper", "market:spy_drop", True, observed_at=10,
        threshold=2, value=-3, reason="benchmark_drop")

    same_day = store.active_watch_conditions("acct-a", "paper", "2026-10-07", "AAPL")
    next_day = store.active_watch_conditions("acct-a", "paper", "2026-10-08", "AAPL")
    assert {row["condition_key"] for row in same_day} == {
        "ticker_loss:AAPL", "market:spy_drop"}
    assert {row["condition_key"] for row in next_day} == {"market:spy_drop"}
    assert store.active_watch_conditions("acct-b", "paper", "2026-10-07", "AAPL") == []


def test_condition_updates_report_transitions_and_persist_fresh_evidence(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)

    assert store.set_watch_condition(
        "acct-a", "paper", "market:vix_high", True, observed_at=10,
        threshold=35, value=41, reason="volatility_high") is True
    assert store.set_watch_condition(
        "acct-a", "paper", "market:vix_high", True, observed_at=20,
        threshold=35, value=42, reason="volatility_high") is False
    assert store.set_watch_condition(
        "acct-a", "paper", "market:vix_high", False, observed_at=30,
        threshold=35, value=30, reason="fresh_clear") is True

    condition = ExecutionStore(path).watch_condition("acct-a", "paper", "market:vix_high")
    assert condition["active"] is False
    assert condition["activated_at"] == 10
    assert condition["observed_at"] == 30
    assert condition["threshold"] == 35
    assert condition["observed_value"] == 30
    assert condition["reason"] == "fresh_clear"


def test_first_inactive_observation_is_not_a_condition_clear_transition(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")

    assert store.set_watch_condition(
        "acct-a", "paper", "market:spy_drop", False, observed_at=10,
        threshold=2, value=-1, reason="fresh_below_threshold") is False
    assert store.watch_condition("acct-a", "paper", "market:spy_drop")["active"] is False


def test_ticker_condition_reactivates_for_a_new_session(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")

    assert store.set_watch_condition(
        "acct-a", "paper", "ticker_loss:AAPL", True, observed_at=10,
        session_date="2026-10-07", threshold=8, value=-9, reason="position_loss") is True
    assert store.set_watch_condition(
        "acct-a", "paper", "ticker_loss:AAPL", True, observed_at=20,
        session_date="2026-10-08", threshold=8, value=-10, reason="position_loss") is True

    condition = store.watch_condition("acct-a", "paper", "ticker_loss:AAPL")
    assert condition["session_date"] == "2026-10-08"
    assert condition["activated_at"] == 20
    assert store.active_watch_conditions("acct-a", "paper", "2026-10-08", "AAPL")


def test_watch_action_reservation_is_unique_per_account_mode_session_ticker_and_action(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    details = {"qty": 4, "entry_basis": 100, "bid": 90, "loss_pct": -10}

    assert store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                     "close", "watch-aapl-1", details)
    assert not store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                          "close", "watch-aapl-2", details)
    assert store.reserve_watch_action("acct-a", "paper", "2026-10-08", "AAPL",
                                      "close", "watch-aapl-3", details)
    assert store.reserve_watch_action("acct-a", "live", "2026-10-07", "AAPL",
                                      "close", "watch-aapl-4", details)
    assert store.reserve_watch_action("acct-b", "paper", "2026-10-07", "AAPL",
                                      "close", "watch-aapl-5", details)

    reopened = ExecutionStore(path)
    assert reopened.update_watch_action("watch-aapl-1", "reserved", "pending_approval",
                                        intent_id="intent-1")
    record = reopened.watch_action("watch-aapl-1")
    assert record["status"] == "pending_approval"
    assert record["intent_id"] == "intent-1"
    assert record["body"] == details
    assert not reopened.update_watch_action("watch-aapl-1", "reserved", "submitted")


def test_action_can_be_recovered_by_natural_key_after_restart(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL", "close",
                              "stable-watch-action", {"qty": 4})

    recovered = ExecutionStore(path).watch_action_for(
        "acct-a", "paper", "2026-10-07", "AAPL", "close")
    assert recovered["action_id"] == "stable-watch-action"
    assert recovered["status"] == "reserved"
    assert recovered["body"] == {"qty": 4}


def test_pending_watch_notifications_and_closes_are_recoverable(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    for action_type, status, action_id in (
        ("block", "reserved", "block-aapl"),
        ("notify", "notification_failed", "notify-msft"),
        ("close", "reserved", "close-nvda"),
    ):
        assert store.reserve_watch_action(
            "acct-a", "paper", "2026-10-07", action_id.split("-")[1],
            action_type, action_id, {"action": action_type},
        )
        if status != "reserved":
            assert store.update_watch_action(action_id, "reserved", status)

    notifications = store.pending_watch_notifications("acct-a", "paper", "2026-10-07")
    closes = store.pending_watch_closes("acct-a", "paper", "2026-10-07")
    assert {row["action_id"] for row in notifications} == {"block-aapl", "notify-msft"}
    assert [row["action_id"] for row in closes] == ["close-nvda"]
    assert store.update_watch_action("close-nvda", "reserved", "submitted")
    assert store.pending_watch_closes("acct-a", "paper", "2026-10-07") == []


def test_pending_watch_notifications_include_prior_sessions_but_not_future_sessions(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    for account, mode, session, action_id in (
        ("acct-a", "paper", "2026-10-06", "old-alert"),
        ("acct-a", "paper", "2026-10-08", "future-alert"),
        ("acct-b", "paper", "2026-10-06", "other-account"),
        ("acct-a", "live", "2026-10-06", "other-mode"),
    ):
        assert store.reserve_watch_action(account, mode, session, "AAPL", "notify",
                                          action_id, {"loss_pct": -10, "bid": 90,
                                                      "average_entry_price": 100})

    pending = store.pending_watch_notifications("acct-a", "paper", "2026-10-07")

    assert [row["action_id"] for row in pending] == ["old-alert"]


def test_watch_notification_claim_is_exclusive_across_store_instances(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    assert store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                     "notify", "alert-aapl", {"loss_pct": -10})

    def claim():
        return ExecutionStore(path).claim_watch_notification("alert-aapl", now=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: claim(), range(2)))

    assert sum(item is not None for item in claims) == 1
    assert not ExecutionStore(path).claim_watch_notification("alert-aapl", now=11)


def test_stale_watch_notification_claim_can_be_recovered(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                     "notify", "alert-aapl", {"loss_pct": -10})

    first = store.claim_watch_notification("alert-aapl", now=10)

    assert first is not None
    assert store.claim_watch_notification("alert-aapl", now=69) is None
    recovered = store.claim_watch_notification("alert-aapl", now=70)
    assert recovered is not None
    assert recovered["body"]["notification_started_at"] == 70
    assert not store.finish_watch_notification(
        "alert-aapl", claim_id=first["body"]["notification_claim_id"], delivered=True, now=70)
    assert store.finish_watch_notification(
        "alert-aapl", claim_id=recovered["body"]["notification_claim_id"], delivered=True, now=71)


def test_watch_notification_heartbeat_prevents_reclaim_during_slow_delivery(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                     "notify", "alert-aapl", {"loss_pct": -10})

    claim = store.claim_watch_notification("alert-aapl", now=10)

    assert claim
    assert store.renew_watch_notification("alert-aapl", claim["body"]["notification_claim_id"],
                                          now=69)
    assert store.claim_watch_notification("alert-aapl", now=128) is None
    assert store.claim_watch_notification("alert-aapl", now=129) is not None


def test_watch_notification_completion_releases_retry_after_failure(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.reserve_watch_action("acct-a", "paper", "2026-10-07", "AAPL",
                                     "notify", "alert-aapl", {"loss_pct": -10})

    claim = store.claim_watch_notification("alert-aapl", now=10)
    assert claim
    assert store.finish_watch_notification("alert-aapl", claim_id=claim["body"]["notification_claim_id"],
                                           delivered=False, now=11)
    action = store.watch_action("alert-aapl")

    assert action["status"] == "notification_failed"
    assert action["body"]["notification_status"] == "notification_failed"
    assert store.claim_watch_notification("alert-aapl", now=12)


def test_watch_failures_are_durable_and_success_resets_notification_streak(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)

    assert store.record_watch_failure("acct-a", "paper", at=10, reason="provider_timeout") == 1
    assert store.record_watch_failure("acct-a", "paper", at=20, reason="provider_timeout") == 2
    assert store.mark_watch_failures_notified("acct-a", "paper", count=2)
    assert not store.mark_watch_failures_notified("acct-a", "paper", count=2)

    reopened = ExecutionStore(path)
    assert reopened.watch_state("acct-a", "paper")["consecutive_failures"] == 2
    reopened.record_watch_pass("acct-a", "paper", "2026-10-07", at=30,
                               last_data_age_seconds=0.5)
    state = reopened.watch_state("acct-a", "paper")
    assert state["consecutive_failures"] == 0
    assert state["notified_failures"] == 0
    assert state["failure_reason"] is None


def test_execution_lock_can_fail_after_a_bounded_wait(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")

    with store.execution_lock():
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="execution lock busy"), store.execution_lock(timeout=0.1):
            pytest.fail("contended lock unexpectedly acquired")
        elapsed = time.monotonic() - started

    assert 0.08 <= elapsed < 0.5


@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan"), True])
def test_execution_lock_rejects_invalid_bounded_wait(timeout, tmp_path):
    store = ExecutionStore(tmp_path / "state.db")

    with pytest.raises(ValueError, match="execution lock timeout"), store.execution_lock(timeout=timeout):
        pass
