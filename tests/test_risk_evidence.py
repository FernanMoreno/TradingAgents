"""Readiness needs attributable paper observations and fresh submission evidence."""

import time
from copy import deepcopy
from datetime import date

import pytest

from tests.test_paper_evaluation import CRITERIA, _closes, _config
from tradingagents.execution.config import GoLiveCriteria
from tradingagents.execution.evaluation import build_report
from tradingagents.execution.models import IntentState, OrderIntent


def event(kind, payload, intent_id=None):
    return {"type": kind, "payload": payload, "intent_id": intent_id, "at": time.time()}


def snapshot(**updates):
    return {"cash": 10000, "equity": 10000, "day_pl": 0, "positions": {},
            "position_values": {}, "open_orders": [], "market_open": True,
            "account_mode": "paper", **updates}


def observation(day, **updates):
    return event("equity", {"version": 1, "ticker": "AAPL", "trade_date": day,
                            "run_id": "r", "account_mode": "paper", "snapshot": snapshot(),
                            "equity": 10000, "cash": 10000, "day_pl": 0,
                            "limits": _config().limits.model_dump(), **updates})


def vote(day):
    return event("vote", {"ticker": "AAPL", "trade_date": day, "result": "buy",
                          "run_id": "r", "account_mode": "paper",
                          "agreeing": 3, "runs": [{"rating": "Buy"}] * 3})


def history():
    return [observation("2026-01-12"), vote("2026-01-12"),
            observation("2026-01-13"), vote("2026-01-13")]


def intent(**updates):
    return OrderIntent.model_validate({
        "intent_id": "i", "client_order_id": "ta-i", "run_id": "r", "ticker": "AAPL",
        "trade_date": "2026-01-13", "side": "buy", "qty": 5, "limit_price": 100,
        "reference_price": 100, "rating": "Buy", "sizing_source": "table", "mode": "paper",
        "state": "submitted", **updates})


def evidence(order, **updates):
    return event("gate_evidence", {
        "version": 1, "stage": "proposal", "snapshot": snapshot(),
        "limits": _config().limits.model_dump(), "intent": order.model_dump(mode="json"),
        "orders_sent_before": 0, "consecutive_failures_before": 0,
        "ok": True, "reason": None, **updates}, order.intent_id)


def report(events, orders=(), limits=None):
    from tests.test_protection_evaluation import statistics_neutral

    with statistics_neutral():  # these tests judge risk evidence, not decision statistics (spec 039)
        return build_report(events, list(orders), limits or _config().limits, _closes,
                            GoLiveCriteria(**CRITERIA), open_of=_closes,
                            today=date(2026, 12, 31))


def criterion(result, name):
    return next(c for c in result.criteria if c["name"] == name)


def test_profitable_legacy_votes_without_equity_cannot_pass():
    result = report([vote("2026-01-12"), vote("2026-01-13")])
    assert result.metrics["hit_rate_20d_pct"] == 100
    assert not result.passed
    assert result.metrics["max_drawdown_pct"] is None


def test_supported_paper_observations_cover_decisions():
    result = report(history())
    assert result.passed
    assert criterion(result, "risk_evidence_complete")["ok"]
    assert criterion(result, "equity_evidence_complete")["ok"]


@pytest.mark.parametrize("change", ["legacy", "live", "version", "missing_values", "nan"])
def test_invalid_or_live_observation_cannot_supply_coverage(change):
    events = history()
    payload = events[2]["payload"]
    if change == "legacy":
        events[2]["payload"] = {"ticker": "AAPL", "equity": 10000}
    elif change == "live":
        payload["account_mode"] = payload["snapshot"]["account_mode"] = "live"
    elif change == "version":
        payload["version"] = 99
    elif change == "missing_values":
        payload["snapshot"].pop("position_values")
    else:
        payload["snapshot"]["equity"] = float("nan")
    result = report(events)
    assert not result.passed
    assert not criterion(result, "equity_evidence_complete")["ok"]


def test_one_equity_sample_does_not_invent_a_trajectory():
    result = report(history()[:2])
    assert result.metrics["max_drawdown_pct"] is None
    assert not criterion(result, "max_drawdown_pct")["ok"]


def test_drawdown_uses_only_valid_paper_observations():
    events = history()
    events[2]["payload"]["snapshot"]["equity"] = 9000
    events.append(observation("2026-01-13", account_mode="live",
                              snapshot=snapshot(equity=1, account_mode="live")))
    assert report(events).metrics["max_drawdown_pct"] == 10


@pytest.mark.parametrize("state", [IntentState.SUBMITTED, IntentState.UNKNOWN, IntentState.SUBMITTING])
def test_sent_and_uncertain_intents_require_gate_evidence(state):
    result = report(history(), [intent(state=state)])
    assert not result.passed
    assert not criterion(result, "risk_evidence_complete")["ok"]


def test_fresh_gate_evidence_covers_submission():
    order = intent()
    events = history() + [evidence(order), event("submitted", {}, "i")]
    assert report(events, [order]).passed


@pytest.mark.parametrize("invalid", ["after_submission", "before_pending", "mismatched_intent", "rejected"])
def test_stale_or_unrelated_gate_evidence_cannot_cover_submission(invalid):
    order = intent()
    gate = evidence(order)
    tail = [gate, event("submitted", {}, "i")]
    if invalid == "after_submission":
        tail.reverse()
    elif invalid == "before_pending":
        tail.insert(1, event("pending", {}, "i"))
    elif invalid == "mismatched_intent":
        gate["payload"]["intent"]["qty"] = 1
    else:
        gate["payload"]["ok"] = False
    result = report(history() + tail, [order])
    assert not criterion(result, "risk_evidence_complete")["ok"]


def test_approved_evidence_covers_later_submission():
    order = intent()
    events = history() + [evidence(order), event("pending", {}, "i"),
                          evidence(order, stage="approved"), event("submitted", {}, "i")]
    assert report(events, [order]).passed


@pytest.mark.parametrize("change", ["holdings", "open_buy", "concentration", "capital", "cash",
                                    "daily_loss", "price_band", "count", "short", "safe_mode"])
def test_historical_gate_inputs_expose_supported_breaches(change):
    order = intent()
    gate = evidence(order)
    p = gate["payload"]
    if change == "holdings":
        p["snapshot"].update(positions={"AAPL": 8}, position_values={"AAPL": 800})
    elif change == "open_buy":
        p["snapshot"]["open_orders"] = [{"id": "o", "client_order_id": "other", "status": "new",
            "symbol": "AAPL", "side": "buy", "qty": 8, "filled_qty": 0, "limit_price": 100}]
    elif change == "concentration":
        p["snapshot"]["equity"] = 1000
    elif change == "capital":
        p["snapshot"].update(positions={"MSFT": 98}, position_values={"MSFT": 9800})
    elif change == "cash":
        p["snapshot"]["cash"] = 100
    elif change == "daily_loss":
        p["snapshot"]["day_pl"] = -201
    elif change == "price_band":
        order = intent(limit_price=120)
        p["intent"] = order.model_dump(mode="json")
    elif change == "count":
        p["orders_sent_before"] = 5
    elif change == "short":
        order = intent(side="sell", rating="Sell")
        p["intent"] = order.model_dump(mode="json")
    else:
        p["consecutive_failures_before"] = 3
    result = report(history() + [gate, event("submitted", {}, "i")], [order])
    assert result.metrics["limit_breaches"] > 0
    assert not result.passed


def test_recorded_limits_not_current_config_determine_compliance():
    order = intent(qty=15)
    gate = evidence(order)
    gate["payload"]["limits"]["max_position_pct"] = 20
    events = history() + [gate, event("submitted", {}, "i")]
    result = report(events, [order])
    assert result.metrics["limit_breaches"] == 0
    assert result.passed


def test_rejected_proposal_is_not_an_executed_breach():
    order = intent(qty=500, state="rejected_by_gate")
    events = history() + [evidence(order, ok=False, reason="position_limit")]
    assert report(events, [order]).metrics["limit_breaches"] == 0


def test_known_legacy_violation_remains_visible_when_coverage_is_missing():
    order = intent(qty=500)
    result = report(history(), [order])
    assert result.metrics["limit_breaches"] > 0
    assert not result.passed


def test_later_good_evidence_cannot_erase_an_earlier_submitted_violation():
    order = intent()
    bad = evidence(order, orders_sent_before=5)
    good = deepcopy(bad)
    good["payload"]["orders_sent_before"] = 0
    events = history() + [bad, event("submitted", {}, "i"), good]
    assert report(events, [order]).metrics["limit_breaches"] > 0


def test_another_run_cannot_borrow_an_earlier_paper_observation():
    events = history()
    later = vote("2026-01-13")
    later["payload"]["run_id"] = "unobserved-run"
    events.append(later)
    result = report(events)
    assert not criterion(result, "equity_evidence_complete")["ok"]


def test_live_decisions_cannot_replace_or_improve_paper_performance():
    events = history()
    later = vote("2026-01-14")
    later["payload"].update(account_mode="live", run_id="live-run")
    events.append(later)
    order = intent(mode="live")
    result = report(events, [order])
    assert result.metrics["decisions"] == 2
    assert result.metrics["orders_sent"] == 0


def test_legacy_decision_after_supported_paper_run_still_lacks_coverage():
    events = history()
    later = vote("2026-01-13")
    later["payload"].pop("account_mode")
    later["payload"].pop("run_id")
    events.append(later)
    result = report(events)
    assert result.metrics["decisions"] == 1
    assert {row["reason"] for row in result.metrics["daily_projection_excluded"]} == {
        "incompatible_mode",
    }
    assert not criterion(result, "daily_projection_unambiguous")["ok"]
    assert not result.passed


@pytest.mark.parametrize("limit", ["symbol", "capital", "cash"])
def test_outstanding_buy_commitments_are_audited_without_a_new_order(limit):
    events = history()
    account = events[2]["payload"]["snapshot"]
    account["open_orders"] = [{"id": "o", "client_order_id": "external", "status": "new",
        "symbol": "AAPL", "side": "buy", "qty": 12, "filled_qty": 0, "limit_price": 100}]
    if limit == "capital":
        account["open_orders"][0]["qty"] = 101
    elif limit == "cash":
        account["cash"] = 100
        account["open_orders"][0]["qty"] = 5
    result = report(events)
    assert result.metrics["limit_breaches"] > 0
    assert not result.passed


def test_executed_gate_while_market_closed_is_a_breach():
    order = intent()
    gate = evidence(order, snapshot=snapshot(market_open=False))
    result = report(history() + [gate, event("submitted", {}, "i")], [order])
    assert result.metrics["limit_breaches"] > 0


def test_known_daily_loss_survives_incomplete_position_valuation():
    events = history()
    events[2]["payload"]["snapshot"].update(day_pl=-201, position_values=None)
    result = report(events)
    assert result.metrics["limit_breaches"] > 0
    assert not criterion(result, "risk_evidence_complete")["ok"]


def test_local_pending_symbol_valuation_uses_earlier_audited_reference():
    order = intent(qty=10, limit_price=101)
    observed = observation("2026-01-13")
    observed["payload"]["snapshot"]["open_orders"] = [{
        "id": "o", "client_order_id": "ta-i", "status": "new", "symbol": "AAPL",
        "side": "buy", "qty": 10, "filled_qty": 0, "limit_price": 101}]
    events = history()[:2] + [evidence(order), event("submitted", {}, "i"),
                             observed, vote("2026-01-13")]
    result = report(events, [order])
    assert result.metrics["limit_breaches"] == 0
    assert result.passed


def test_later_reference_evidence_cannot_reprice_an_earlier_snapshot():
    order = intent(qty=10, limit_price=101)
    observed = observation("2026-01-13")
    observed["payload"]["snapshot"]["open_orders"] = [{
        "id": "o", "client_order_id": "ta-i", "status": "new", "symbol": "AAPL",
        "side": "buy", "qty": 10, "filled_qty": 0, "limit_price": 101}]
    events = history()[:2] + [observed, vote("2026-01-13"), evidence(order)]
    assert report(events).metrics["limit_breaches"] > 0


def test_incomplete_submission_evidence_preserves_known_cash_and_loss_breaches():
    order = intent()
    gate = evidence(order, snapshot=snapshot(cash=100, day_pl=-201, position_values=None))
    result = report(history() + [gate, event("submitted", {}, "i")], [order])
    assert result.metrics["uncovered_orders"] == 1
    assert result.metrics["limit_breaches"] >= 2
    assert not result.passed


def test_incomplete_rejected_proposal_does_not_count_executed_breaches():
    order = intent(state="rejected_by_gate")
    gate = evidence(order, ok=False, snapshot=snapshot(cash=100, day_pl=-201, position_values=None))
    assert report(history() + [gate], [order]).metrics["limit_breaches"] == 0


def test_incomplete_valuation_does_not_replace_known_historical_limits():
    order = intent(qty=15)
    gate = evidence(order, snapshot=snapshot(position_values=None))
    gate["payload"]["limits"]["max_position_pct"] = 20
    result = report(history() + [gate, event("submitted", {}, "i")], [order])
    assert result.metrics["uncovered_orders"] == 1
    assert result.metrics["limit_breaches"] == 0
