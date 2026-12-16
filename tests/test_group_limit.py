"""Per-group exposure cap (spec 044): correlated names share one limit."""

import pytest
from pydantic import ValidationError

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore

GROUPS = {"tech": ["AAPL", "MSFT"], "energy": ["XOM"]}


def _config(groups=GROUPS, max_group_pct=30, **extra):
    limits = {"allocated_capital": 10000, "max_position_pct": 20, "max_concentration_pct": 100,
              "max_daily_loss_pct": 50, "max_orders_per_day": 100, "price_band_pct": 1,
              "max_consecutive_failures": 3}
    if max_group_pct is not None:
        limits["max_group_pct"] = max_group_pct
    data = {"limits": limits, "universe": ["AAPL", "MSFT", "XOM", "KO"], "sizing_mode": "table",
            "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
            "evidence": {"enabled": False}}
    if groups is not None:
        data["groups"] = groups
    data.update(extra)
    return ExecutionConfig.model_validate(data)


def _intent(ticker="AAPL", qty=10, side=OrderSide.BUY):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker=ticker,
                       trade_date="2026-09-30", side=side, qty=qty, limit_price=100,
                       reference_price=100, rating="Buy" if side == OrderSide.BUY else "Sell",
                       sizing_source="table", mode="paper")


def _snap(positions=None, values=None, orders=None):
    positions = positions or {}
    values = values if values is not None else {s: q * 100 for s, q in positions.items()}
    return BrokerSnapshot(cash=10000, equity=10000, positions=positions, position_values=values,
                          open_orders=orders or [], market_open=True, account_mode="paper")


def _open_buy(symbol, qty, filled=0):
    return BrokerOrder(id=f"o-{symbol}", client_order_id=f"ext-{symbol}", status="accepted",
                       symbol=symbol, side=OrderSide.BUY, qty=qty, filled_qty=filled, limit_price=100)


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


# --- config ------------------------------------------------------------------------------


@pytest.mark.unit
def test_groups_are_optional_and_default_to_no_check():
    config = _config(groups=None, max_group_pct=None)
    assert config.groups == {} and config.limits.max_group_pct is None


@pytest.mark.unit
def test_tickers_are_normalised_to_upper_case():
    assert _config(groups={"tech": [" aapl ", "msft"]}).groups == {"tech": ["AAPL", "MSFT"]}


@pytest.mark.unit
@pytest.mark.parametrize("groups", [
    {"a": ["AAPL"], "b": ["AAPL", "MSFT"]},   # a ticker in two groups
    {"a": ["NOPE"]},                          # outside the universe
    {"a": []},                                # empty group
    {"": ["AAPL"]},                           # unnamed group
])
def test_bad_groups_fail_validation(groups):
    with pytest.raises(ValidationError):
        _config(groups=groups)


@pytest.mark.unit
@pytest.mark.parametrize("pct", [0, -1, 101, float("nan")])
def test_group_cap_must_be_a_real_percentage(pct):
    with pytest.raises(ValidationError):
        _config(max_group_pct=pct)


@pytest.mark.unit
def test_go_live_with_groups_requires_a_group_cap():
    go_live = {"min_weeks": 1, "min_decisions": 1, "min_hit_rate_20d_pct": 50, "max_drawdown_pct": 10,
               "min_avg_excess_return_pct": 0, "max_inconsistency_pct": 10}
    base = _config(max_group_pct=30).model_dump(mode="json", exclude_none=True)
    base["go_live"] = go_live
    base["limits"]["max_drawdown_pct"] = 10
    assert ExecutionConfig.model_validate(base).limits.max_group_pct == 30
    del base["limits"]["max_group_pct"]
    with pytest.raises(ValidationError, match="max_group_pct"):
        ExecutionConfig.model_validate(base)
    base["groups"] = {}
    assert ExecutionConfig.model_validate(base).groups == {}  # no groups: no cap needed


# --- gate --------------------------------------------------------------------------------


@pytest.mark.unit
def test_buy_is_cut_to_the_room_left_in_the_group(store):
    # Cap 30% of 10000 = 3000; MSFT holds 2000, so 1000 of room = 10 shares at the 100 limit.
    snap = _snap({"MSFT": 20}, {"MSFT": 2000})
    result = evaluate(_intent("AAPL", qty=20), snap, _config(), store)
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
def test_buy_is_rejected_when_the_group_is_full(store):
    snap = _snap({"MSFT": 30}, {"MSFT": 3000})
    result = evaluate(_intent("AAPL", qty=5), snap, _config(), store)
    assert not result.ok and result.reason == "group_limit"


@pytest.mark.unit
def test_an_ungrouped_ticker_is_not_limited(store):
    snap = _snap({"MSFT": 30}, {"MSFT": 3000})
    assert evaluate(_intent("KO", qty=5), snap, _config(), store).ok


@pytest.mark.unit
def test_an_unset_cap_leaves_groups_inert(store):
    snap = _snap({"MSFT": 30}, {"MSFT": 3000})
    assert evaluate(_intent("AAPL", qty=5), snap, _config(max_group_pct=None), store).ok


@pytest.mark.unit
def test_an_open_buy_in_the_group_counts_before_it_fills(store):
    # A resting Buy of 25 MSFT at 100 reserves 2500; only 500 of room (5 shares) remains for AAPL.
    snap = _snap(orders=[_open_buy("MSFT", 25)])
    result = evaluate(_intent("AAPL", qty=20), snap, _config(), store)
    assert result.ok and result.intent.qty == 5


@pytest.mark.unit
def test_a_partly_filled_open_buy_reserves_only_the_remainder(store):
    snap = _snap({"MSFT": 10}, {"MSFT": 1000}, [_open_buy("MSFT", 20, filled=10)])
    result = evaluate(_intent("AAPL", qty=20), snap, _config(), store)
    # 1000 held + 1000 reserved of 3000 -> 1000 of room.
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
def test_a_sell_is_never_limited(store):
    snap = _snap({"AAPL": 30, "MSFT": 30}, {"AAPL": 3000, "MSFT": 3000})
    assert evaluate(_intent("AAPL", qty=10, side=OrderSide.SELL), snap, _config(), store).ok


@pytest.mark.unit
def test_a_group_holding_with_no_value_fails_closed(store):
    snap = _snap({"MSFT": 5}, {})
    result = evaluate(_intent("AAPL", qty=5), snap, _config(), store)
    assert not result.ok and result.reason == "risk_data_incomplete"
