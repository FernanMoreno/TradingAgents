"""The exit coordinator composes with ordinary gate and maintenance boundaries."""
import time
from types import SimpleNamespace

import pytest

from tests.prepared_execution import submit_rating
from tests.test_post_fill_execution import config
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import IntentState, OrderSide
from tradingagents.execution.protection import protection_pass
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def setup_exit(tmp_path, mode="paper"):
    store = ExecutionStore(tmp_path / "exit.db")
    broker = FakeBroker(10000, 11000, {"AAPL": 10}, mode=mode,
                        position_prices={"AAPL": 100}, next_close=time.time() + 3600,
                        position_instruments=(
                            {"AAPL": {"ticker": "AAPL", "isin": "US0378331005",
                                      "exchange_id": "LSX", "currency": "EUR",
                                      "data_symbol": "AAPL"}}
                            if mode == "live" else None
                        ))
    broker._capabilities = broker._capabilities.model_copy(update={"ioc_limit_exit": True})
    cfg = config().model_copy(update={"allow_live": mode == "live"})
    audit = AuditLog(store)
    assert not protection_pass(store, broker, cfg, audit).blocked
    intent = build_intent({"rating": "Sell"}, None, "AAPL", "2026-10-01", "exit-run",
                          cfg, broker.snapshot(), 100)
    return store, broker, cfg, audit, intent


def test_gate_qualifies_owned_full_exit_without_mutating_stops(tmp_path):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    before = {key: value.model_dump() for key, value in broker.orders.items()}
    result = evaluate(intent, broker.snapshot(), cfg, store,
                      protection_capabilities=SimpleNamespace(position_stops=True, ioc_limit_exit=True))
    assert result.ok, result.reason
    assert result.intent.qty == 10
    assert result.intent.exit_protection_mode == "serial_ioc"
    assert {key: value.model_dump() for key, value in broker.orders.items()} == before


@pytest.mark.parametrize("mutation", ["partial", "capability", "native", "foreign", "daily_limit"])
def test_exit_preflight_keeps_safeguards(tmp_path, mutation):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    caps = SimpleNamespace(position_stops=True, ioc_limit_exit=True)
    if mutation == "partial":
        intent = intent.model_copy(update={"qty": 5})
    elif mutation == "capability":
        caps.ioc_limit_exit = False
    elif mutation == "native":
        cfg = config("native_first_fill")
    elif mutation == "foreign":
        order = next(iter(broker.orders.values()))
        broker.orders["foreign"] = order.model_copy(update={"id": "foreign", "client_order_id": "foreign"})
    else:
        cfg = cfg.model_copy(update={"limits": cfg.limits.model_copy(update={"max_orders_per_day": 0})})
    result = evaluate(intent, broker.snapshot(), cfg, store, protection_capabilities=caps)
    assert not result.ok
    assert all(order.status == "accepted" for order in broker.orders.values())


def test_runner_routes_exit_through_coordinator_then_restores_remainder(tmp_path):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.SUBMITTED, outcome.reason
    sells = [order for order in broker.orders.values() if order.side == OrderSide.SELL
             and order.order_type == "limit"]
    assert len(sells) == 1 and sells[0].time_in_force == "ioc"
    assert sells[0].qty == 10 and sells[0].limit_price == intent.limit_price
    held = broker.snapshot().position_qty("AAPL")
    stops = [order for order in broker.snapshot().open_orders if order.order_type == "stop"]
    assert sum(order.qty - order.filled_qty for order in stops) == held
    assert store.orders_sent_on(outcome.intent.execution_date) == 1


class SingleOrderExitFakeBroker(FakeBroker):
    def __init__(self, *args, exit_fill_qty=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_fill_qty = exit_fill_qty

    def capabilities(self):
        return SimpleNamespace(
            position_stops=True, first_fill_protected=False, ioc_limit_exit=False,
            single_order_exit=True, atomic_protected_exit=False,
        )

    def submit_limit(self, intent):
        order = super().submit_limit(intent)
        order.order_class = "simple"
        order.time_in_force = "gfd"
        if self.exit_fill_qty:
            order = self.fill(intent.client_order_id, self.exit_fill_qty, intent.limit_price)
        return order


@pytest.mark.parametrize("filled", [0, 4])
def test_trade_republic_gfd_limit_exit_cancels_remainder_then_restores_stops(tmp_path, filled):
    store = ExecutionStore(tmp_path / "serial-market.db")
    broker = SingleOrderExitFakeBroker(
        10000, 11000, {"AAPL": 10}, mode="paper", position_prices={"AAPL": 100},
        next_close=time.time() + 3600, exit_fill_qty=filled,
    )
    cfg = config().model_copy(update={"allow_live": True})
    audit = AuditLog(store)
    assert not protection_pass(store, broker, cfg, audit).blocked
    intent = build_intent({"rating": "Sell"}, None, "AAPL", "2026-10-01", "serial-market",
                          cfg, broker.snapshot(), 100)

    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "serial-market", lambda _: 100)

    assert outcome.state == IntentState.SUBMITTED, outcome.reason
    exit_order = broker.find_order(intent.client_order_id)
    assert exit_order is not None
    assert exit_order.order_type == "limit"
    assert exit_order.time_in_force == "gfd"
    assert exit_order.limit_price == intent.limit_price
    assert exit_order.status in {"canceled", "filled"}
    snapshot = broker.snapshot()
    assert snapshot.position_qty("AAPL") == 10 - filled
    stops = [order for order in snapshot.open_orders if order.order_type == "stop"]
    assert sum(order.qty - order.filled_qty for order in stops) == 10 - filled


def test_pending_exit_rejects_changed_original_account_before_new_evidence(tmp_path):
    from tradingagents.execution.approval import ApprovalPolicy
    from tradingagents.execution.pending import process_pending
    store, broker, cfg, audit, intent = setup_exit(tmp_path, mode="live")
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100, approval=ApprovalPolicy(), live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert store.decide(outcome.intent.intent_id, "approve", "test", "operator")[0]
    broker.account_key = "different-account"
    process_pending(store, broker, cfg, audit, time.time(), live_enabled=True)
    saved = store.get_intent(outcome.intent.intent_id)
    assert saved.state == IntentState.REJECTED_BY_GATE
    assert saved.reason == "post_fill_approval_scope_changed"
    assert all(order.order_type == "stop" and order.status == "accepted"
               for order in broker.orders.values())


@pytest.mark.parametrize("filled", [0, 4, 10])
def test_ioc_fill_restores_only_residual_shares(tmp_path, filled):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    broker.ioc_fill_qty = filled
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.SUBMITTED, outcome.reason
    snapshot = broker.snapshot()
    assert snapshot.position_qty("AAPL") == 10 - filled
    stops = [order for order in snapshot.open_orders if order.order_type == "stop"]
    assert sum(order.qty for order in stops) == 10 - filled
    assert all(order.stop_price >= 95 for order in stops)


class MissingExitBroker(FakeBroker):
    def submit_ioc_exit(self, intent):
        from tradingagents.execution.broker.port import BrokerUnknownResult
        self.exit_posts = getattr(self, "exit_posts", 0) + 1
        raise BrokerUnknownResult("exit acknowledgement lost; query not visible")


def test_unknown_exit_restart_preserves_reservation_without_resending(tmp_path):
    from tradingagents.execution.risk import execution_snapshot, risk_context
    store, original, cfg, audit, intent = setup_exit(tmp_path)
    broker = MissingExitBroker(10000, 11000, {"AAPL": 10}, position_prices={"AAPL": 100},
                              next_close=time.time() + 3600, capabilities=original.capabilities())
    broker.orders = original.orders
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.UNKNOWN, outcome.reason
    restarted = ExecutionStore(tmp_path / "exit.db")
    # Durable exit ownership must survive an intent-state corruption too.
    assert restarted.transition(outcome.intent.intent_id, IntentState.UNKNOWN, IntentState.FAILED)
    result = protection_pass(restarted, broker, cfg, AuditLog(restarted))
    assert result.blocked
    assert broker.exit_posts == 1
    assert not [order for order in broker.snapshot().open_orders if order.order_type == "stop"]
    risk = risk_context(execution_snapshot(broker, restarted), "AAPL", 100)
    assert risk["sell_qty"] == 10


def test_original_paper_exit_scope_includes_reference_and_run_identity(tmp_path):
    from tradingagents.execution.gate import GateResult
    from tradingagents.execution.post_fill import validate_post_fill_approval_scope
    from tradingagents.execution.telemetry import record_gate_evidence
    store = ExecutionStore(tmp_path / "approval.db")
    broker = FakeBroker(10000, 11000, {"AAPL": 10})
    cfg = config()
    audit = AuditLog(store)
    snapshot = broker.snapshot()
    intent = build_intent({"rating": "Sell"}, None, "AAPL", "2026-10-01", "original",
                          cfg, snapshot, 100)
    record_gate_evidence(audit, intent, snapshot, cfg, store, GateResult(True, intent), "proposal")
    for change in ({"reference_price": 101}, {"run_id": "changed"}, {"stop_loss_price": 90},
                   {"trade_date": "2026-10-02"}):
        with pytest.raises(ValueError, match="approval_scope_changed"):
            validate_post_fill_approval_scope(intent.model_copy(update=change), snapshot, audit)


def test_prepared_exit_blocks_new_buy_even_if_policy_disabled(tmp_path):
    store = ExecutionStore(tmp_path / "prepared.db")
    broker = FakeBroker(10000, 11000, {"AAPL": 1})
    cfg = config().model_copy(update={"protection": None})
    assert store.save_post_fill_exit({
        "exit_id": "exit-1", "account_key": broker.account_key, "mode": "paper",
        "intent_id": "sell-1", "client_order_id": "sell-cid", "run_id": "sell-run",
        "ticker": "AAPL", "execution_date": "2026-10-01", "qty": 10,
        "limit_price": 100, "floor": 95, "policy_pct": 5, "pass_interval_seconds": 5,
        "prepared_at": time.time(), "session_close": time.time() + 3600,
        "parents": [], "stops": [], "state": "prepared", "dispatch_started": False,
    })
    intent = build_intent({"rating": "Buy"}, None, "AAPL", "2026-10-01", "buy-run",
                          cfg, broker.snapshot(), 100)
    result = evaluate(intent, broker.snapshot(), cfg, store)
    assert not result.ok and result.reason == "post_fill_exit_unresolved"


@pytest.mark.parametrize("policy", [None, "native_first_fill"])
def test_marked_exit_cannot_fall_back_when_policy_changes(tmp_path, policy):
    from tradingagents.execution.runner import _submit
    store = ExecutionStore(tmp_path / "changed-policy.db")
    broker = FakeBroker(10000, 11000, {"AAPL": 10})
    cfg = config(policy) if policy else config().model_copy(update={"protection": None})
    intent = build_intent({"rating": "Sell"}, None, "AAPL", "2026-10-01", "exit",
                          cfg, broker.snapshot(), 100).model_copy(update={"exit_protection_mode": "serial_ioc"})
    store.insert_intent(intent)
    outcome = _submit(intent, broker, store, AuditLog(store), config=cfg)
    assert outcome.state == IntentState.REJECTED_BY_GATE
    assert outcome.reason == "post_fill_exit_policy_changed"
    assert not broker.orders


def test_live_exit_requires_durable_human_approval_then_submits_exact_ioc(tmp_path):
    from tradingagents.execution.pending import process_pending
    store, broker, cfg, audit, intent = setup_exit(tmp_path, mode="live")
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert outcome.intent.exit_protection_mode == "serial_ioc"
    assert all(order.status == "accepted" and order.order_type == "stop"
               for order in broker.orders.values())
    assert store.decide(outcome.intent.intent_id, "approve", "test", "operator")[0]
    process_pending(store, broker, cfg, audit, time.time(), live_enabled=True)
    saved = store.get_intent(outcome.intent.intent_id)
    assert saved.state == IntentState.SUBMITTED, saved.reason
    sent = broker.find_order(saved.client_order_id)
    assert sent.qty == outcome.intent.qty and sent.limit_price == outcome.intent.limit_price
    assert sent.time_in_force == "ioc"
    assert store.orders_sent_on(saved.execution_date) == 1


@pytest.mark.parametrize("change", ["quantity", "limit", "reference", "permission", "approval"])
def test_approved_live_exit_rechecks_exact_scope_and_permission(tmp_path, change):
    from tradingagents.execution.pending import process_pending
    store, broker, cfg, audit, intent = setup_exit(tmp_path, mode="live")
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    if change == "approval":
        # A state transition alone is not a human decision record.
        assert store.transition(outcome.intent.intent_id, IntentState.PENDING_APPROVAL, IntentState.APPROVED)
    else:
        assert store.decide(outcome.intent.intent_id, "approve", "test", "operator")[0]
    changes = {"quantity": {"qty": 9}, "limit": {"limit_price": 99.1}, "reference": {"reference_price": 100.5}}
    if change in changes:
        saved = store.get_intent(outcome.intent.intent_id)
        store.replace_body(saved.model_copy(update=changes[change]))
    process_pending(store, broker, cfg, audit, time.time(), live_enabled=change != "permission")
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.REJECTED_BY_GATE
    assert all(order.status == "accepted" and order.order_type == "stop"
               for order in broker.orders.values())


def test_definitive_exit_rejection_restores_stop_before_return(tmp_path):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    broker.fail_next = "error"
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.FAILED
    stops = [order for order in broker.snapshot().open_orders if order.order_type == "stop"]
    assert sum(order.qty for order in stops) == 10
    assert all(order.stop_price >= 95 for order in stops)


def test_stop_fill_during_cancellation_aborts_ioc_and_restores_only_residual(tmp_path):
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    cancel = broker.cancel

    def fill_then_cancel(order_id):
        order = next(order for order in broker.orders.values() if order.id == order_id)
        broker.fill(order.client_order_id, 3, 95)
        cancel(order_id)

    broker.cancel = fill_then_cancel
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.FAILED
    assert not [order for order in broker.orders.values() if order.time_in_force == "ioc"]
    assert broker.snapshot().position_qty("AAPL") == 7
    stops = [order for order in broker.snapshot().open_orders if order.order_type == "stop"]
    assert sum(order.qty for order in stops) == 7


def test_entry_parent_canceled_before_stop_and_full_exit(tmp_path):
    store = ExecutionStore(tmp_path / "parent.db")
    audit = AuditLog(store)
    broker = FakeBroker(10000, 10000, next_close=time.time() + 3600)
    cfg = config()
    buy = submit_rating("Buy", "AAPL", "2026-10-01", cfg, broker, store, audit,
                     "entry-run", lambda _: 100)
    assert buy.state == IntentState.SUBMITTED
    broker.fill(buy.intent.client_order_id, 3, 100)
    assert not protection_pass(store, broker, cfg, audit).blocked
    parent_id = broker.find_order(buy.intent.client_order_id).id
    stop_id = next(order.id for order in broker.snapshot().open_orders if order.order_type == "stop")
    canceled = []
    cancel = broker.cancel

    def record_cancel(order_id):
        canceled.append(order_id)
        cancel(order_id)

    broker.cancel = record_cancel
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.SUBMITTED, outcome.reason
    assert canceled[:2] == [parent_id, stop_id]
    exit_order = broker.find_order(outcome.intent.client_order_id)
    assert exit_order.qty == 3 and exit_order.time_in_force == "ioc"
    assert store.orders_sent_on(outcome.intent.execution_date) == 2


def test_pending_exit_respects_exhausted_run_budget_before_cancellation(tmp_path):
    from tradingagents.execution.approval import ApprovalPolicy
    from tradingagents.execution.pending import process_pending
    store, broker, cfg, audit, intent = setup_exit(tmp_path)
    queued = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                        "exit-run", lambda _: 100, approval=ApprovalPolicy())
    assert store.decide(queued.intent.intent_id, "approve", "test", "operator")[0]
    assert process_pending(store, broker, cfg, audit, time.time(), deadline=5,
                           monotonic=lambda: 6) == []
    assert store.get_intent(queued.intent.intent_id).state == IntentState.APPROVED
    assert all(order.status == "accepted" and order.order_type == "stop"
               for order in broker.orders.values())


def test_unknown_exit_repairs_only_new_unreserved_holdings(tmp_path):
    store, original, cfg, audit, intent = setup_exit(tmp_path)
    broker = MissingExitBroker(10000, 11000, {"AAPL": 10}, position_prices={"AAPL": 100},
                              next_close=time.time() + 3600, capabilities=original.capabilities())
    broker.orders = original.orders
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.UNKNOWN
    broker.positions["AAPL"] = 13
    assert protection_pass(store, broker, cfg, audit).blocked
    stops = [order for order in broker.snapshot().open_orders if order.order_type == "stop"]
    assert sum(order.qty for order in stops) == 3
    assert broker.exit_posts == 1


def test_unknown_exit_reservation_never_makes_incomplete_order_book_complete(tmp_path):
    store, original, cfg, audit, intent = setup_exit(tmp_path)
    broker = MissingExitBroker(10000, 11000, {"AAPL": 10}, position_prices={"AAPL": 100},
                              next_close=time.time() + 3600, capabilities=original.capabilities())
    broker.orders = original.orders
    assert submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                      "exit-run", lambda _: 100).state == IntentState.UNKNOWN
    broker.positions["AAPL"] = 13
    snapshot = broker.snapshot
    broker.snapshot = lambda: snapshot().model_copy(update={"open_orders": None})
    result = protection_pass(store, broker, cfg, audit)
    assert result.blocked
    assert not [order for order in broker.orders.values()
                if order.order_type == "stop" and order.status == "accepted"]


def test_immutable_exit_reservation_overrides_mutated_intent_quantity(tmp_path):
    from tradingagents.execution.risk import execution_snapshot, risk_context
    store, original, cfg, audit, intent = setup_exit(tmp_path)
    broker = MissingExitBroker(10000, 11000, {"AAPL": 10}, position_prices={"AAPL": 100},
                              next_close=time.time() + 3600, capabilities=original.capabilities())
    broker.orders = original.orders
    outcome = submit_rating("Sell", "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == IntentState.UNKNOWN
    saved = store.get_intent(outcome.intent.intent_id)
    store.replace_body(saved.model_copy(update={"qty": 3, "ticker": "MSFT"}))
    snapshot = execution_snapshot(broker, store)
    assert risk_context(snapshot, "AAPL", 100)["sell_qty"] == 10
    assert risk_context(snapshot, "MSFT", 100)["sell_qty"] == 0
    assert broker.exit_posts == 1
