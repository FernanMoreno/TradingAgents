"""Decision-to-intent conversion, sizing, and the deterministic risk gate (US1 + US4)."""

import pytest

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot, OrderSide
from tradingagents.execution.store import ExecutionStore


def _config(**overrides):
    data = {
        "limits": {
            "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
            "max_daily_loss_pct": 2, "max_orders_per_day": 2, "price_band_pct": 1,
            "max_consecutive_failures": 3,
        },
        "universe": ["AAPL", "MSFT"],
        "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
        # The evidence rule has its own tests (test_execution_evidence_rule.py).
        "evidence": {"enabled": False},
    }
    data.update(overrides)
    return ExecutionConfig.model_validate(data)


def _snap(**overrides):
    base = {"cash": 10000.0, "equity": 10000.0, "day_pl": 0.0, "positions": {},
            "market_open": True, "account_mode": "paper", "open_orders": []}
    base.update(overrides)
    base.setdefault("position_values", {symbol: qty * 100 for symbol, qty in base["positions"].items()})
    return BrokerSnapshot(**base)


def _build(rating="Buy", trader=None, ticker="AAPL", snap=None, config=None, price=100.0):
    return build_intent(
        decision={"rating": rating} if rating else None,
        trader=trader, ticker=ticker, trade_date="2026-09-25", run_id="run-1",
        config=config or _config(), snapshot=snap or _snap(), reference_price=price,
    )


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


# --- intents -------------------------------------------------------------------


@pytest.mark.unit
def test_buy_sizes_to_table_weight_of_position_cap():
    intent = _build("Buy")
    # 10% of 10000 = 1000 at weight 1.0 -> 10 shares at 100.
    assert intent.side == OrderSide.BUY and intent.qty == 10
    assert intent.limit_price == pytest.approx(101.0)
    assert intent.sizing_source == "table"


@pytest.mark.unit
def test_overweight_uses_its_fraction_and_tops_up_existing_holding():
    intent = _build("Overweight", snap=_snap(positions={"AAPL": 2}))
    # target 500 -> 5 shares, 2 held -> buy 3.
    assert intent.qty == 3


@pytest.mark.unit
@pytest.mark.parametrize("rating", ["Hold", None])
def test_hold_or_missing_structured_decision_produces_no_intent(rating):
    assert _build(rating) is None


@pytest.mark.unit
def test_sell_closes_the_whole_position_and_underweight_half():
    snap = _snap(positions={"AAPL": 8})
    sell = _build("Sell", snap=snap)
    under = _build("Underweight", snap=snap)
    assert (sell.side, sell.qty) == (OrderSide.SELL, 8)
    assert (under.side, under.qty) == (OrderSide.SELL, 4)
    assert sell.limit_price == pytest.approx(99.0)


@pytest.mark.unit
def test_sell_without_a_position_produces_no_intent():
    assert _build("Sell") is None


@pytest.mark.unit
def test_llm_clipped_never_exceeds_the_table_cap():
    cfg = _config(sizing_mode="llm_clipped")
    bigger = _build("Buy", trader={"position_sizing": "50% of portfolio"}, config=cfg)
    smaller = _build("Buy", trader={"position_sizing": "5%"}, config=cfg)
    garbage = _build("Buy", trader={"position_sizing": "a lot"}, config=cfg)
    assert bigger.qty == 10 and bigger.sizing_source == "llm_clipped"
    assert smaller.qty == 5
    assert garbage.qty == 10 and garbage.sizing_source == "table"


@pytest.mark.unit
def test_client_order_id_is_deterministic():
    assert _build("Buy").client_order_id == _build("Buy").client_order_id


# --- gate ----------------------------------------------------------------------


@pytest.mark.unit
def test_valid_intent_passes(store):
    result = evaluate(_build("Buy"), _snap(), _config(), store)
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
def test_ticker_outside_universe_is_rejected(store):
    intent = _build("Buy", config=_config(universe=["AAPL", "MSFT", "TSLA"]), ticker="TSLA")
    result = evaluate(intent, _snap(), _config(), store)
    assert not result.ok and result.reason == "outside_universe"


@pytest.mark.unit
def test_market_closed_is_rejected(store):
    result = evaluate(_build("Buy"), _snap(market_open=False), _config(), store)
    assert result.reason == "market_closed"


@pytest.mark.unit
def test_live_account_is_rejected_in_this_increment(store):
    result = evaluate(_build("Buy"), _snap(account_mode="live"), _config(), store)
    assert result.reason == "live_not_enabled"


@pytest.mark.unit
def test_selling_more_than_held_is_rejected_no_shorts(store):
    intent = _build("Sell", snap=_snap(positions={"AAPL": 8}))
    result = evaluate(intent, _snap(positions={"AAPL": 3}), _config(), store)
    assert result.reason == "short_not_allowed"


@pytest.mark.unit
def test_position_cap_reduces_quantity(store):
    intent = _build("Buy").model_copy(update={"qty": 50})
    result = evaluate(intent, _snap(), _config(), store)
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
def test_concentration_cap_uses_equity(store):
    intent = _build("Buy")
    # Equity 2000: 25% = 500 -> at most 5 shares despite the 1000 position cap.
    result = evaluate(intent, _snap(equity=2000.0, cash=2000.0), _config(), store)
    assert result.ok and result.intent.qty == 5


@pytest.mark.unit
def test_insufficient_cash_reduces_or_rejects(store):
    result = evaluate(_build("Buy"), _snap(cash=0.0), _config(), store)
    assert result.reason == "insufficient_cash"


@pytest.mark.unit
def test_orders_per_day_limit(store):
    from tradingagents.execution.models import IntentState
    for n in range(2):
        i = _build("Buy").model_copy(update={"intent_id": f"x{n}", "client_order_id": f"c{n}"})
        store.insert_intent(i)
        store.transition(i.intent_id, IntentState.PROPOSED, IntentState.SUBMITTED)
    result = evaluate(_build("Buy"), _snap(), _config(), store)
    assert result.reason == "max_orders_per_day"


# --- US4: kill switch, daily loss, safe mode ------------------------------------


@pytest.mark.unit
def test_kill_switch_blocks_everything(store):
    store.activate_kill_switch("manual", activated_by="operator")
    result = evaluate(_build("Buy"), _snap(), _config(), store)
    assert result.reason == "kill_switch"


@pytest.mark.unit
def test_daily_loss_limit_trips_the_kill_switch(store):
    # 2% of 10000 = 200.
    result = evaluate(_build("Buy"), _snap(day_pl=-250.0), _config(), store)
    assert result.reason == "max_daily_loss"
    status = store.kill_switch()
    assert status.active and status.activated_by == "daily_loss"


@pytest.mark.unit
def test_safe_mode_after_consecutive_failures(store):
    for _ in range(3):
        store.record_failure()
    result = evaluate(_build("Buy"), _snap(), _config(), store)
    assert result.reason == "safe_mode"


@pytest.mark.unit
def test_safe_mode_still_allows_reducing_exposure(store):
    for _ in range(3):
        store.record_failure()
    intent = _build("Sell", snap=_snap(positions={"AAPL": 8}))
    result = evaluate(intent, _snap(positions={"AAPL": 8}), _config(), store)
    assert result.ok
