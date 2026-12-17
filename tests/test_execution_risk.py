"""Outstanding commitments and cross-date allocation use real store state."""
import math

import pytest

from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    IntentState,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.store import ExecutionStore


def _config():
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 1000, "max_position_pct": 50,
                   "max_concentration_pct": 100, "max_daily_loss_pct": 10,
                   "max_orders_per_day": 100, "price_band_pct": 1, "max_consecutive_failures": 3},
        "universe": ["AAPL", "MSFT"], "sizing_mode": "table", "evidence": {"enabled": False},
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
    })


def _intent(**changes):
    data = {'intent_id': "i", 'client_order_id': "c", 'run_id': "r", 'ticker': "AAPL", 'trade_date': "2026-09-30", 'side': OrderSide.BUY, 'qty': 5, 'limit_price': 100, 'reference_price': 100, 'rating': "Buy", 'sizing_source': "table", 'mode': "paper"}
    data.update(changes)
    return OrderIntent(**data)


def _order(**changes):
    data = {'id': "o", 'client_order_id': "external", 'status': "accepted", 'symbol': "AAPL", 'side': OrderSide.BUY, 'qty': 5, 'filled_qty': 0, 'limit_price': 100}
    data.update(changes)
    return BrokerOrder(**data)


def _snapshot(**changes):
    data = {'cash': 2000, 'equity': 2000, 'positions': {}, 'position_values': {}, 'open_orders': [], 'market_open': True, 'account_mode': "paper"}
    data.update(changes)
    return BrokerSnapshot(**data)


@pytest.fixture
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


def test_accepted_buy_reserves_symbol_capacity(store):
    broker = FakeBroker(2000, 2000)
    broker.submit_limit(_intent())
    result = evaluate(_intent(client_order_id="next"), broker.snapshot(), _config(), store)
    assert not result.ok


def test_accepted_buy_reserves_cash_for_another_symbol(store):
    broker = FakeBroker(500, 2000)
    broker.submit_limit(_intent())
    result = evaluate(_intent(ticker="MSFT"), broker.snapshot(), _config(), store)
    assert not result.ok


def test_outstanding_sell_cannot_reserve_same_shares(store):
    broker = FakeBroker(1000, 2000, positions={"AAPL": 5})
    broker.submit_limit(_intent(side=OrderSide.SELL))
    result = evaluate(_intent(side=OrderSide.SELL), broker.snapshot(), _config(), store)
    assert not result.ok


def test_allocation_is_account_wide_and_does_not_credit_pending_sales(store):
    snapshot = _snapshot(positions={"MSFT": 9}, position_values={"MSFT": 900},
                         open_orders=[_order(symbol="MSFT", side=OrderSide.SELL, qty=9)])
    result = evaluate(_intent(), snapshot, _config(), store)
    assert result.ok and result.intent.qty == 1


def test_partial_fill_reserves_only_remaining_buy_qty(store):
    snapshot = _snapshot(positions={"AAPL": 2}, position_values={"AAPL": 200},
                         open_orders=[_order(qty=4, filled_qty=2, status="partially_filled")])
    result = evaluate(_intent(), snapshot, _config(), store)
    assert result.ok and result.intent.qty == 1


def test_quote_estimated_portfolio_values_do_not_authorize_risk_increasing_buys(store):
    from tradingagents.execution.risk import risk_context

    snapshot = _snapshot(
        positions={"AAPL": 2},
        position_values={"AAPL": 400},
        position_values_estimated=True,
        equity_estimated=True,
    )

    context = risk_context(snapshot, "AAPL", 100)
    outcome = evaluate(_intent(), snapshot, _config(), store)

    assert context["orders_complete"] is True
    assert context["complete"] is False
    assert outcome.ok is False
    assert outcome.reason == "risk_data_incomplete"


@pytest.mark.parametrize("status", ["pending_cancel", "pending_replace", "suspended", "held", "done_for_day"])
def test_nonterminal_status_retains_reservation(store, status):
    result = evaluate(_intent(), _snapshot(open_orders=[_order(status=status)]), _config(), store)
    assert not result.ok


@pytest.mark.parametrize("status", ["filled", "canceled", "expired", "rejected", "replaced"])
def test_terminal_status_releases_remaining_reservation(store, status):
    result = evaluate(_intent(), _snapshot(open_orders=[_order(status=status)]), _config(), store)
    assert result.ok and result.intent.qty == 5


@pytest.mark.parametrize("snapshot", [
    _snapshot(open_orders=None), _snapshot(position_values=None),
    _snapshot(positions={"MSFT": 1}, position_values={}),
    _snapshot(open_orders=[_order(limit_price=None)]),
    _snapshot(open_orders=[_order(qty=None)]),
    _snapshot(open_orders=[_order(limit_price=math.nan)]),
])
def test_missing_or_nonfinite_risk_inputs_block_buys(store, snapshot):
    assert not evaluate(_intent(), snapshot, _config(), store).ok


def test_missing_values_allow_reducing_sell_but_missing_order_list_does_not(store):
    intent = _intent(side=OrderSide.SELL)
    snapshot = _snapshot(positions={"AAPL": 5}, position_values=None)
    assert evaluate(intent, snapshot, _config(), store).ok
    assert not evaluate(intent, snapshot.model_copy(update={"open_orders": None}), _config(), store).ok


@pytest.mark.parametrize("state", [IntentState.SUBMITTING, IntentState.UNKNOWN, IntentState.SUBMITTED])
@pytest.mark.parametrize("lookup", ["absent", "error", "active", "terminal"])
def test_local_cross_date_reservations_merge_without_duplicates(store, state, lookup):
    from tradingagents.execution.risk import execution_snapshot, risk_context
    intent = _intent(state=state, trade_date="2026-09-28")
    store.insert_intent(intent)
    broker = FakeBroker(2000, 2000)
    if lookup in {"active", "terminal"}:
        order = broker.submit_limit(intent)
        if lookup == "terminal":
            broker.cancel(order.id)
    if lookup == "error":
        def missing(client_id):
            raise BrokerUnknownResult("temporarily unavailable")
        broker.find_order = missing
    snapshot = execution_snapshot(broker, store)
    risk = risk_context(snapshot, "AAPL", 100)
    assert risk["buy_qty"] == (0 if lookup == "terminal" else 5)
    assert risk["reserved_cash"] == (0 if lookup == "terminal" else 500)
    assert risk["complete"]


def test_execution_snapshot_partial_lookup_reserves_only_remainder(store):
    from tradingagents.execution.risk import execution_snapshot, risk_context
    store.insert_intent(_intent(state=IntentState.UNKNOWN))
    broker = FakeBroker(1000, 2000)
    order = broker.submit_limit(_intent())
    order.filled_qty = 2
    broker.positions["AAPL"] = 2
    context = risk_context(execution_snapshot(broker, store), "AAPL", 100)
    assert context["held_qty"] == 2 and context["buy_qty"] == 3
    assert context["capital_used"] == 500


@pytest.mark.parametrize("field", ["cash", "equity", "day_pl"])
@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_nonfinite_account_inputs_block_every_order(store, field, side):
    symbol = "AAPL" if side == OrderSide.SELL else "MSFT"
    snapshot = _snapshot(positions={symbol: 5}, position_values={symbol: 500},
                         **{field: math.nan})
    assert not evaluate(_intent(side=side), snapshot, _config(), store).ok


def test_duplicate_broker_identity_cannot_hide_extra_reservation(store):
    from tradingagents.execution.risk import execution_snapshot, risk_context
    broker = FakeBroker(2000, 2000)
    broker.snapshot = lambda: _snapshot(open_orders=[_order(qty=1), _order(qty=5)])
    snapshot = execution_snapshot(broker, store)
    assert not risk_context(snapshot, "AAPL", 100)["complete"]


def test_overflowed_commitment_cannot_create_complete_context():
    from tradingagents.execution.risk import risk_context
    snapshot = _snapshot(open_orders=[_order(qty=1e308, limit_price=1e308)])
    assert not risk_context(snapshot, "AAPL", 100)["complete"]


def test_partial_lookup_refreshes_holdings_before_new_capacity(store):
    from tradingagents.execution.risk import execution_snapshot
    store.insert_intent(_intent(state=IntentState.SUBMITTED))
    samples = iter([
        _snapshot(),
        _snapshot(positions={"AAPL": 4}, position_values={"AAPL": 400}),
    ])
    broker = FakeBroker(2000, 2000)
    broker.snapshot = lambda: next(samples)
    broker.find_order = lambda client_id: _order(client_order_id="c", qty=5, filled_qty=4,
                                                status="partially_filled")
    snapshot = execution_snapshot(broker, store)
    assert snapshot.position_qty("AAPL") == 4
    assert not evaluate(_intent(client_order_id="next"), snapshot, _config(), store).ok


def test_daily_count_uses_execution_date_without_changing_order_identity(store):
    config = _config()
    config.limits.max_orders_per_day = 1
    first = _intent(state=IntentState.SUBMITTED, trade_date="2026-09-01").model_copy(
        update={"execution_date": "2026-09-30"})
    store.insert_intent(first)
    second = _intent(intent_id="second", client_order_id="second", ticker="MSFT",
                     trade_date="2026-09-02").model_copy(update={"execution_date": "2026-09-30"})
    assert store.get_intent("i").execution_date == "2026-09-30"
    assert store.orders_sent_on("2026-09-30") == 1
    result = evaluate(second, _snapshot(), config, store)
    assert result.reason == "max_orders_per_day"
    assert store.get_intent("i").client_order_id == "c"
    assert store.get_intent("i").trade_date == "2026-09-01"


def test_daily_count_unaudited_legacy_body_reserves_every_day(store):
    store.insert_intent(_intent(state=IntentState.UNKNOWN, trade_date="2026-09-01"))
    with store.connect() as conn:
        conn.execute("UPDATE intents SET body = json_remove(body, '$.execution_date')")
    assert store.orders_sent_on("2026-09-01") == 1
    assert store.orders_sent_on("2026-09-30") == 1
