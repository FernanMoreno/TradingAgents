"""Explicit paper post-fill entries retain ordinary execution safeguards."""
import time

import pytest

from tests.prepared_execution import submit_rating
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig, ProtectionPolicy
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore


def config(mode="post_fill"):
    cfg = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 2,
                   "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "sizing_mode": "table", "rating_weights": {"Buy": 1, "Overweight": .5, "Underweight": .5},
        "universe": ["AAPL"],
    })
    return cfg.model_copy(update={"protection": ProtectionPolicy(
        enabled=True, entry_protection_mode=mode, max_loss_per_position_pct=5,
        pass_interval_seconds=5, confirmation_timeout_seconds=2,
        entry_expiry_minutes_before_close=5)})


def run(store, broker, cfg=None, **kwargs):
    return submit_rating("Buy", "AAPL", "2026-10-01", cfg or config(), broker,
                         store, AuditLog(store), "post-fill", lambda _: 100, **kwargs)


@pytest.mark.unit
def test_explicit_paper_post_fill_submits_simple_entry_with_evidence_size(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    assert outcome.state == IntentState.SUBMITTED
    assert outcome.intent.qty == 5
    assert outcome.intent.entry_protection_mode == "post_fill"
    parent = broker.find_order(outcome.intent.client_order_id)
    assert parent.time_in_force == "gtc" and not parent.legs
    assert len(broker.orders) == 1


@pytest.mark.unit
def test_strict_default_still_refuses(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker, config("native_first_fill"))
    assert outcome.reason == "protection_capability_unsupported"
    assert not broker.orders


@pytest.mark.unit
def test_invalid_original_close_refuses_before_broker_mutation(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=None)
    outcome = run(store, broker)
    assert outcome.state == IntentState.REJECTED_BY_GATE
    assert not broker.orders
    assert any(e["type"] == "gate" and not e["payload"]["ok"]
               for e in AuditLog(store).events(intent_id=outcome.intent.intent_id))


@pytest.mark.unit
def test_manual_approval_preserves_already_reduced_quantity(tmp_path):
    from tradingagents.execution.approval import ApprovalPolicy
    from tradingagents.execution.pending import process_pending
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=time.time() + 3600)
    cfg = config()
    outcome = run(store, broker, cfg, approval=ApprovalPolicy())
    assert outcome.state == IntentState.PENDING_APPROVAL and outcome.intent.qty == 5
    assert not broker.orders
    assert store.decide(outcome.intent.intent_id, "approve", "test", "operator")[0]
    process_pending(store, broker, cfg, AuditLog(store), time.time())
    sent = store.get_intent(outcome.intent.intent_id)
    assert sent.state == IntentState.SUBMITTED and sent.qty == 5


@pytest.mark.unit
def test_approved_post_fill_uses_exchange_date_after_utc_midnight(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from tradingagents.execution.approval import ApprovalPolicy
    from tradingagents.execution.pending import process_pending

    fixed_now = datetime(2026, 10, 1, 23, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: fixed_now)
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=fixed_now + 3600)
    outcome = run(store, broker, approval=ApprovalPolicy(), now=lambda: fixed_now)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert store.decide(outcome.intent.intent_id, "approve", "test", "operator")[0]

    process_pending(store, broker, config(), AuditLog(store), fixed_now)

    sent = store.get_intent(outcome.intent.intent_id)
    assert sent.state == IntentState.SUBMITTED
    assert sent.execution_date == "2026-10-02"


class MissingUnknownBroker(FakeBroker):
    def submit_limit(self, intent):
        from tradingagents.execution.broker.port import BrokerUnknownResult
        self.posts = getattr(self, "posts", 0) + 1
        raise BrokerUnknownResult("reply lost; lookup still 404")


@pytest.mark.unit
def test_unknown_missing_lookup_blocks_restart_without_duplicate_parent(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    broker = MissingUnknownBroker(10000, 10000, next_close=time.time() + 3600)
    first = run(store, broker)
    assert first.state == IntentState.UNKNOWN
    restarted = ExecutionStore(path)
    second = run(restarted, broker)
    assert broker.posts == 1
    assert restarted.protection_blocked(broker.account_key, "paper")
    assert second.state == IntentState.UNKNOWN


@pytest.mark.unit
def test_post_fill_live_waits_for_approval_with_live_permission(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, mode="live", next_close=time.time() + 3600)
    cfg = config().model_copy(update={"allow_live": True})
    outcome = run(store, broker, cfg, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert not broker.orders


class ImmediateFillBroker(FakeBroker):
    def submit_limit(self, intent):
        order = super().submit_limit(intent)
        self.fill(intent.client_order_id, intent.qty, intent.limit_price)
        return order


@pytest.mark.unit
def test_accepted_fill_gets_standalone_stop_before_runner_returns(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = ImmediateFillBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    assert outcome.state == IntentState.SUBMITTED
    stops = [o for o in broker.orders.values() if o.order_type == "stop"]
    assert len(stops) == 1 and stops[0].qty == 5 and stops[0].protection_active
    assert stops[0].parent_order_id is None


@pytest.mark.unit
def test_definite_refusal_closes_prepared_journal(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(10000, 10000, next_close=time.time() + 3600, fail_next="error")
    outcome = run(store, broker)
    assert outcome.state == IntentState.FAILED
    assert not broker.orders
    assert not store.protection_blocked(broker.account_key, "paper")


@pytest.mark.unit
def test_unknown_parent_blocks_new_buy_even_after_policy_disabled(tmp_path):
    from tradingagents.execution.gate import evaluate
    from tradingagents.execution.intents import build_intent
    store = ExecutionStore(tmp_path / "state.db")
    broker = MissingUnknownBroker(10000, 10000, next_close=time.time() + 3600)
    assert run(store, broker).state == IntentState.UNKNOWN
    disabled = config().model_copy(update={"protection": None})
    candidate = build_intent({"rating": "Buy"}, None, "AAPL", "2026-10-01", "new-run",
                             disabled, broker.snapshot(), 100)
    result = evaluate(candidate, broker.snapshot(), disabled, store)
    assert not result.ok and result.reason == "post_fill_unresolved"


@pytest.mark.unit
def test_submitting_audit_precedes_immediate_fill(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    broker = ImmediateFillBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    parent = broker.find_order(outcome.intent.client_order_id)
    events = AuditLog(store).events(outcome.intent.intent_id)
    submitting = [e for e in events if e["type"] == "submitting"]
    assert len(submitting) == 1
    assert submitting[0]["at"] <= parent.filled_at
    assert submitting[0]["payload"]["entry_protection_mode"] == "post_fill"


class UnknownStopBroker(ImmediateFillBroker):
    def submit_stop(self, stop):
        from tradingagents.execution.broker.port import BrokerUnknownResult
        raise BrokerUnknownResult("stop acceptance unknown; lookup 404")


@pytest.mark.unit
def test_terminal_parent_unknown_stop_blocks_disabled_policy_buy(tmp_path):
    from tradingagents.execution.gate import evaluate
    from tradingagents.execution.intents import build_intent
    store = ExecutionStore(tmp_path / "state.db")
    broker = UnknownStopBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    assert outcome.state == IntentState.SUBMITTED
    rows = store.list_post_fills(broker.account_key, "paper")
    assert len(rows) == 1 and rows[0]["state"] == "terminal"
    assert store.protection_blocked(broker.account_key, "paper")
    disabled = config().model_copy(update={"protection": None})
    candidate = build_intent({"rating": "Buy"}, None, "AAPL", "2026-10-01", "second-run",
                             disabled, broker.snapshot(), 100)
    result = evaluate(candidate, broker.snapshot(), disabled, store)
    assert not result.ok and result.reason == "post_fill_unresolved"


@pytest.mark.unit
def test_disabled_policy_missing_account_cannot_hide_unknown_journal(tmp_path):
    from tradingagents.execution.gate import evaluate
    from tradingagents.execution.intents import build_intent
    store = ExecutionStore(tmp_path / "state.db")
    broker = MissingUnknownBroker(10000, 10000, next_close=time.time() + 3600)
    assert run(store, broker).state == IntentState.UNKNOWN
    disabled = config().model_copy(update={"protection": None})
    snapshot = broker.snapshot().model_copy(update={"account_key": None})
    candidate = build_intent({"rating": "Buy"}, None, "AAPL", "2026-10-01", "new-run",
                             disabled, snapshot, 100)
    result = evaluate(candidate, snapshot, disabled, store)
    assert not result.ok and result.reason == "post_fill_account_unknown"
