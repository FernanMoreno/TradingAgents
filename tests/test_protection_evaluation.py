"""Historical protection requires immutable, attributed broker fill evidence."""

import time
from copy import deepcopy
from datetime import date
from unittest import mock

import pytest

from tests.test_paper_evaluation import CRITERIA, _closes, _config
from tests.test_risk_evidence import evidence, history, intent
from tradingagents.execution.config import GoLiveCriteria
from tradingagents.execution.evaluation import build_report

STAMP = 1768262400.0  # 2026-01-13 UTC; execution day, not the analysis label.


def _statistics_neutral(metrics, criteria, only=None):
    """These suites judge protection readiness, not decision statistics (spec 039)."""
    rows = [("min_evaluated_20d", 0), ("min_hit_rate_20d_pct", 0), ("min_avg_excess_return_pct", 0)]
    return [{"name": n, "value": v, "threshold": 0, "ok": True}
            for n, v in rows if only is None or n in only]


def statistics_neutral():
    """Context manager: the go-live statistics always pass, for suites about other criteria."""
    return mock.patch("tradingagents.execution.evaluation._evidence_criteria", _statistics_neutral)


def report(events=(), orders=(), **kwargs):
    with statistics_neutral():
        return build_report(list(events), list(orders), _config().limits, _closes,
                            GoLiveCriteria(**CRITERIA), open_of=_closes,
                            today=date(2026, 12, 31), **kwargs)


def protected_history():
    order = intent(execution_date="2026-01-13")
    scope = {"version": 1, "intent_id": order.intent_id, "run_id": order.run_id,
             "ticker": order.ticker, "execution_date": order.execution_date,
             "account_key": "paper-account", "mode": "paper", "group_id": "g",
             "position_epoch": "epoch-1", "native_first_fill": True}
    gate = evidence(order)
    gate["payload"]["snapshot"]["account_key"] = "paper-account"
    gate["at"] = STAMP
    plan = {"type": "protection_entry_plan", "intent_id": order.intent_id,
            "at": STAMP, "payload": {**scope, "stop_price": 95, "policy_pct": 5}}
    submitted = {"type": "submitting", "intent_id": order.intent_id,
                 "at": STAMP + 1, "payload": {}}
    certificate = {"type": "protection_entry_evidence", "intent_id": order.intent_id,
                   "at": STAMP + 4, "payload": {
                       **scope, "complete": True, "submitted_at": STAMP + 1,
                       "parent_status": "filled", "filled_qty": 5,
                       "fills": [{"fill_id": "entry-fill", "qty": 5, "price": 100,
                                  "fill_at": STAMP + 2, "activation_at": STAMP + 2,
                                  "observed_at": STAMP + 3, "covered_qty": 5,
                                  "stop_order_id": "stop-1", "stop_price": 95,
                                  "stop_status": "active", "source": "broker"}]}}
    return order, [gate, plan, submitted, certificate]


def test_legacy_and_empty_history_cannot_invent_protected_entries():
    empty = report()
    assert empty.metrics["protected_entries_pct"] is None
    assert empty.metrics["protection_evidence_complete"] is False
    legacy = report(history(), [intent()])
    assert legacy.metrics["protected_entries_pct"] == 0.0
    assert legacy.metrics["unprotected_entries"] == 1
    assert legacy.metrics["protection_gaps"][0]["duration_seconds"] is None
    assert "protection_evidence_complete" not in {c["name"] for c in legacy.criteria}
    strict = report(history(), [intent()], require_protection=True)
    assert not next(c for c in strict.criteria if c["name"] == "protection_evidence_complete")["ok"]


def test_only_unique_sent_paper_buys_are_entries():
    order = intent()
    orders = [order, order, intent(intent_id="reject", state="rejected"),
              intent(intent_id="queued", state="pending_approval"),
              intent(intent_id="live", mode="live"), intent(intent_id="exit", side="sell")]
    result = report([], orders)
    assert result.metrics["unprotected_entries"] == 1
    assert result.metrics["decisions"] == 0


def test_exact_first_fill_broker_evidence_counts_once():
    order, events = protected_history()
    events.append(deepcopy(events[-1]))
    result = report(events, [order])
    assert result.metrics["protection_evidence_complete"] is True
    assert result.metrics["protected_entries_pct"] == 100.0
    assert result.metrics["protection_gaps"] == []
    assert result.metrics["decisions"] == 0


@pytest.mark.parametrize("field,value", [
    ("intent_id", "other"), ("run_id", "other"), ("account_key", "other"),
    ("mode", "live"), ("execution_date", "2026-01-12"), ("group_id", "other"),
    ("position_epoch", "other"), ("native_first_fill", False), ("complete", False),
    ("filled_qty", float("nan")),
])
def test_wrong_scope_or_incomplete_certificate_is_uncovered(field, value):
    order, events = protected_history()
    events[-1]["payload"][field] = value
    assert report(events, [order]).metrics["protection_evidence_complete"] is False


@pytest.mark.parametrize("field,value", [
    ("activation_at", None), ("activation_at", STAMP + 3),
    ("fill_at", float("nan")), ("fill_at", 1e20), ("covered_qty", 4),
    ("stop_status", "held"), ("source", "repair"), ("price", float("nan")),
    ("stop_price", 94), ("observed_at", STAMP + 1),
])
def test_late_held_nonfinite_or_unsupported_fill_is_uncovered(field, value):
    order, events = protected_history()
    events[-1]["payload"]["fills"][0][field] = value
    result = report(events, [order])
    assert result.metrics["protection_evidence_complete"] is False
    assert result.metrics["unprotected_entries"] == 1


def test_later_repair_or_late_plan_cannot_rewrite_first_fill():
    order, events = protected_history()
    events[1]["at"] = STAMP + 3
    events.append({"type": "protection", "intent_id": order.intent_id, "at": STAMP + 5,
                   "payload": {"action": "placed", "state": "active", "qty": 5}})
    assert report(events, [order]).metrics["protected_entries_pct"] == 0


def test_partial_entry_requires_confirmed_terminal_parent_remainder():
    order, events = protected_history()
    p = events[-1]["payload"]
    p["filled_qty"] = p["fills"][0]["qty"] = p["fills"][0]["covered_qty"] = 2
    assert report(events, [order]).metrics["protected_entries_pct"] == 0
    p["parent_status"] = "canceled"
    assert report(events, [order]).metrics["protected_entries_pct"] == 100


def stop_fill(scope, fill_id, qty, price, trigger=95, **updates):
    return {"type": "protection_stop_fill", "intent_id": scope["intent_id"],
            "at": STAMP + 20, "payload": {
                **{k: scope[k] for k in ("version", "intent_id", "run_id", "ticker",
                                         "execution_date", "account_key", "mode", "group_id",
                                         "position_epoch")},
                "complete": True, "exit_kind": "stop_trigger", "source": "broker",
                "fill_id": fill_id, "stop_order_id": "stop-1", "qty": qty,
                "fill_price": price, "entry_cost": 100, "trigger_price": trigger,
                "policy_pct": 5, "fill_at": STAMP + 10, "observed_at": STAMP + 15,
                **updates}}


def test_stop_prices_and_changing_triggers_are_quantity_weighted_without_rounding():
    order, events = protected_history()
    a = stop_fill(events[-1]["payload"], "a", 2, 94)
    b = stop_fill(events[-1]["payload"], "b", 3, 93, trigger=96)
    events += [a, b, deepcopy(a)]
    result = report(events, [order])
    m = result.metrics
    assert m["protection_slippage_complete"] is True
    assert m["protection_price_loss_pct"] == pytest.approx(6.6)
    assert m["protection_adverse_slippage_pct"] == pytest.approx(2.2)
    assert m["protection_stop_exits"][0]["weighted_exit_price"] == pytest.approx(93.4)
    assert m["protection_stop_exits"][0]["fees"] is None


@pytest.mark.parametrize("field,value", [
    ("entry_cost", None), ("fill_price", None), ("trigger_price", float("nan")),
    ("account_key", "other"), ("intent_id", "other"), ("position_epoch", "other"),
    ("stop_order_id", "other"), ("source", "estimate"), ("fill_at", 1e20),
])
def test_unknown_stop_fill_never_certifies_loss_or_slippage(field, value):
    order, events = protected_history()
    events.append(stop_fill(events[-1]["payload"], "a", 5, 94, **{field: value}))
    m = report(events, [order]).metrics
    assert m["protection_slippage_complete"] is False
    assert m["protection_price_loss_pct"] is None
    assert m["protection_adverse_slippage_pct"] is None


def test_discretionary_exits_do_not_become_stop_trigger_metrics():
    order, events = protected_history()
    events.append(stop_fill(events[-1]["payload"], "a", 5, 90,
                            exit_kind="approved_discretionary"))
    assert report(events, [order]).metrics["protection_price_loss_pct"] is None


def test_late_activation_exposes_measured_gap_without_repair_certification():
    order, events = protected_history()
    events[-1]["payload"]["fills"][0]["activation_at"] = STAMP + 3
    gap = report(events, [order]).metrics["protection_gaps"][0]
    assert gap["duration_seconds"] == 1


def test_actual_maintenance_producer_measures_stop_exit_but_never_entry_coverage(tmp_path):
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.execution.protection import protection_pass
    from tradingagents.execution.store import ExecutionStore

    config = _config(protection={"enabled": True, "max_loss_per_position_pct": 5,
                                 "pass_interval_seconds": 30, "confirmation_timeout_seconds": 10,
                                 "entry_expiry_minutes_before_close": 5})
    broker = FakeBroker(cash=10000, equity=10500, positions={"AAPL": 5}, position_avg_prices={"AAPL": 100},
                        position_prices={"AAPL": 100})
    store = ExecutionStore(tmp_path / "evaluation.db")
    audit = AuditLog(store)
    assert not protection_pass(store, broker, config, audit).blocked
    stop = next(iter(broker.orders.values()))
    broker.fill(stop.client_order_id, 2, 94, at=time.time())
    broker.fill(stop.client_order_id, 3, 93, at=time.time())
    protection_pass(store, broker, config, audit)
    assert audit.verify()[0]
    m = report(audit.events(), [intent()]).metrics
    assert m["protection_price_loss_pct"] == pytest.approx(6.6)
    assert m["protection_adverse_slippage_pct"] == pytest.approx(1.6)
    assert m["protection_slippage_complete"] is True
    assert m["protection_evidence_complete"] is False
    assert m["protected_entries_pct"] == 0


def maintenance_history():
    scope = {"version": 1, "account_key": "a", "mode": "paper", "ticker": "AAPL",
             "position_epoch": "e", "stop_order_id": "s", "protection_id": "p",
             "source": "broker", "entry_cost": 100, "policy_pct": 5}
    placed = {"type": "protection_placed", "at": STAMP + 2, "intent_id": None,
              "payload": {**scope, "qty": 5, "stop_price": 95, "observed_at": STAMP + 1}}
    triggered = {"type": "protection_triggered", "at": STAMP + 6, "intent_id": None,
                 "payload": {**scope, "qty": 5, "trigger_price": 95,
                             "fill_id": "terminal:s:5.0", "cumulative": True, "complete": True,
                             "fill_price": 93.4, "fill_at": STAMP + 4, "observed_at": STAMP + 5}}
    return [placed, triggered]


def test_core_terminal_cumulative_snapshot_has_separate_price_only_metrics():
    m = report(maintenance_history()).metrics
    assert m["protection_price_loss_pct"] == pytest.approx(6.6)
    assert m["protection_slippage_complete"] is True
    assert m["protection_evidence_complete"] is False
    assert m["protected_entries_pct"] is None


@pytest.mark.parametrize("field,value", [
    ("entry_cost", 99), ("trigger_price", 94), ("account_key", "b"),
    ("position_epoch", "reopened"), ("protection_id", "other"),
    ("stop_order_id", "other"), ("cumulative", False), ("qty", 4),
])
def test_core_trigger_requires_exact_historical_acquisition_and_stop(field, value):
    events = maintenance_history()
    events[-1]["payload"][field] = value
    assert report(events).metrics["protection_price_loss_pct"] is None


def test_observed_maintenance_gap_survives_recovery_and_invalidates_same_epoch():
    order, events = protected_history()
    scope = events[-1]["payload"]
    payload = {k: scope[k] for k in ("version", "account_key", "mode", "ticker", "position_epoch")}
    events += [{"type": "protection_gap_detected", "at": STAMP + 10,
                "payload": {**payload, "observed_at": STAMP + 10, "reason": "inactive_stop"}},
               {"type": "protection_gap_recovered", "at": STAMP + 11,
                "payload": {**payload, "observed_at": STAMP + 11}}]
    m = report(events, [order]).metrics
    assert m["protection_evidence_complete"] is False
    assert any(g["reason"] == "inactive_stop" and g["duration_seconds"] is None
               for g in m["protection_gaps"])


def test_core_live_stop_events_cannot_supply_paper_price_metrics():
    events = maintenance_history()
    for event in events:
        event["payload"]["mode"] = "live"
    assert report(events).metrics["protection_price_loss_pct"] is None


def test_stop_fees_are_separate_from_price_loss_bound():
    events = maintenance_history()
    events[-1]["payload"]["fees"] = 2.5
    m = report(events).metrics
    assert m["protection_price_loss_pct"] == pytest.approx(6.6)
    assert m["protection_stop_exits"][0]["fees"] == 2.5
    assert m["protection_stop_exits"][0]["price_loss_within_policy_plus_slippage"]
