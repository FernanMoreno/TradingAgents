"""Conservative account exposure, including invisible local commitments."""
from __future__ import annotations

import math

from tradingagents.execution.broker.port import BrokerPort
from tradingagents.execution.models import (
    TERMINAL_ORDER_STATUSES as TERMINAL_ORDER_STATUSES,
    BrokerOrder,
    BrokerSnapshot,
    IntentState,
    OrderSide,
)
from tradingagents.execution.store import ExecutionStore

_RESERVED_STATES = (IntentState.SUBMITTING, IntentState.UNKNOWN, IntentState.SUBMITTED)


def execution_snapshot(broker: BrokerPort, store: ExecutionStore) -> BrokerSnapshot:
    """Merge all dates' unresolved sends. Sending callers hold execution_lock."""
    snapshot = broker.snapshot()
    if snapshot.open_orders is None:
        return snapshot
    if len({order.client_order_id for order in snapshot.open_orders}) != len(snapshot.open_orders):
        return snapshot.model_copy(update={"open_orders": None})
    orders = {order.client_order_id: order for order in snapshot.open_orders}
    extra = {}
    refresh_holdings = False
    for state in _RESERVED_STATES:
        for intent in store.list_by_state(state):
            if intent.client_order_id in orders:
                continue
            try:
                order = broker.find_order(intent.client_order_id)
            except Exception:
                order = None
            if order is not None and order.filled_qty > 0:
                refresh_holdings = True
            if order is not None and order.status in TERMINAL_ORDER_STATUSES:
                refresh_holdings = True
                continue
            if order is None:
                order = BrokerOrder(id=f"local:{intent.intent_id}", client_order_id=intent.client_order_id,
                                    status=state.value, symbol=intent.ticker, side=intent.side,
                                    qty=intent.qty, limit_price=intent.limit_price)
            else:
                # Legacy acknowledgement adapters may omit order metadata.
                order = order.model_copy(update={
                    "symbol": order.symbol or intent.ticker, "side": order.side or intent.side,
                    "qty": intent.qty if order.qty is None else order.qty,
                    "limit_price": intent.limit_price if order.limit_price is None else order.limit_price,
                })
            extra[intent.client_order_id] = order
    if refresh_holdings:
        # Any positive fill lookup can postdate the first holdings sample,
        # including a partially filled order which still reserves a remainder.
        snapshot = broker.snapshot()
        if snapshot.open_orders is None:
            return snapshot
        if len({order.client_order_id for order in snapshot.open_orders}) != len(snapshot.open_orders):
            return snapshot.model_copy(update={"open_orders": None})
        orders = {order.client_order_id: order for order in snapshot.open_orders}
    for client_id, order in extra.items():
        orders.setdefault(client_id, order)
    merged = snapshot.model_copy(update={"open_orders": list(orders.values())})
    from tradingagents.execution.post_fill_exit import post_fill_exit_reservations
    try:
        # Journal commitments are independent of mutable intent states and
        # survive a missing intent body or an optimistic generic reconciliation.
        for order in post_fill_exit_reservations(store, merged):
            orders[order.client_order_id] = order
    except (ValueError, TypeError, KeyError):
        return snapshot.model_copy(update={"open_orders": None})
    return snapshot.model_copy(update={"open_orders": list(orders.values())})


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def risk_context(snapshot: BrokerSnapshot, ticker: str, reference_price: float) -> dict:
    """Quantities reserve shares; buy limit notionals reserve cash and capital."""
    ticker = ticker.strip().upper()
    held = snapshot.position_qty(ticker)
    orders_complete = (snapshot.open_orders is not None
                       and all(_finite(value) for value in
                               (snapshot.cash, snapshot.equity, snapshot.day_pl))
                       and all(_finite(qty) for qty in snapshot.positions.values()))
    complete = orders_complete and snapshot.position_values is not None
    if snapshot.position_values_estimated or snapshot.equity_estimated:
        complete = False
    complete = complete and all(_finite(value) for value in
                                (snapshot.cash, snapshot.equity, reference_price)) and reference_price > 0
    capital_used = 0.0
    if snapshot.position_values is not None:
        for symbol, qty in snapshot.positions.items():
            if not qty:
                continue
            value = snapshot.position_values.get(symbol)
            if not _finite(value) or (qty > 0 and value < 0):
                complete = False
            else:
                capital_used += max(value, 0)
    buy_qty = sell_qty = reserved_cash = 0.0
    seen = set()
    for order in snapshot.open_orders or []:
        if order.status in TERMINAL_ORDER_STATUSES:
            continue
        if (not order.client_order_id or order.client_order_id in seen or not order.symbol
                or order.side not in (OrderSide.BUY, OrderSide.SELL)
                or not _finite(order.qty) or order.qty < 0
                or not _finite(order.filled_qty) or not 0 <= order.filled_qty <= order.qty):
            orders_complete = complete = False
            continue
        seen.add(order.client_order_id)
        remaining = max(order.qty - order.filled_qty, 0)
        if order.symbol.strip().upper() == ticker:
            if order.side == OrderSide.BUY:
                buy_qty += remaining
            else:
                sell_qty += remaining
        if order.side == OrderSide.BUY and remaining:
            if not _finite(order.limit_price) or order.limit_price <= 0:
                complete = False
            else:
                reserved_cash += remaining * order.limit_price
    capital_used += reserved_cash
    orders_complete = orders_complete and all(_finite(value) for value in (held, buy_qty, sell_qty))
    complete = complete and orders_complete and all(
        _finite(value) for value in (capital_used, reserved_cash, snapshot.cash - reserved_cash))
    return {"complete": bool(complete), "orders_complete": bool(orders_complete),
            "held_qty": held, "buy_qty": buy_qty, "sell_qty": sell_qty,
            "capital_used": capital_used, "reserved_cash": reserved_cash,
            "available_cash": snapshot.cash - reserved_cash}


def currency_of(snapshot: BrokerSnapshot, currencies: dict[str, str], ticker: str) -> str | None:
    """Instrument currency: what the broker reported, else the operator's fallback map."""
    symbol = ticker.strip().upper()
    known = {k.strip().upper(): v for k, v in (snapshot.instrument_currencies or {}).items()}
    value = known.get(symbol) or currencies.get(symbol)
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def currency_exposure(snapshot: BrokerSnapshot, currencies: dict[str, str]) -> dict[str, float] | None:
    """Capital per instrument currency: position values plus open-buy notional.

    Values are in the account currency, so a currency's total is the share of the book
    that moves with it. None when a figure is missing or not finite, or when a held or
    open-buy ticker has no currency from the broker or the fallback map, so the caller
    can fail closed (spec 047).
    """
    if snapshot.position_values is None or snapshot.open_orders is None:
        return None
    totals: dict[str, float] = {}
    for symbol, qty in snapshot.positions.items():
        if not qty:
            continue
        currency = currency_of(snapshot, currencies, symbol)
        value = snapshot.position_values.get(symbol)
        if currency is None or not _finite(value) or value < 0:
            return None
        totals[currency] = totals.get(currency, 0.0) + value
    for order in snapshot.open_orders:
        if order.status in TERMINAL_ORDER_STATUSES or order.side != OrderSide.BUY or not order.symbol:
            continue
        remaining = max((order.qty or 0) - (order.filled_qty or 0), 0)
        if not remaining:
            continue
        currency = currency_of(snapshot, currencies, order.symbol)
        if currency is None or not _finite(order.limit_price) or order.limit_price <= 0:
            return None
        totals[currency] = totals.get(currency, 0.0) + remaining * order.limit_price
    return totals


def group_value(snapshot: BrokerSnapshot, tickers: list[str]) -> float | None:
    """Capital in a group: position values plus the unfilled notional of its open buys.

    None when any figure needed is missing or not finite, so the caller can fail closed.
    """
    members = {t.strip().upper() for t in tickers}
    if snapshot.position_values is None or snapshot.open_orders is None:
        return None
    total = 0.0
    for symbol, qty in snapshot.positions.items():
        if symbol.strip().upper() not in members or not qty:
            continue
        value = snapshot.position_values.get(symbol)
        if not _finite(value) or value < 0:
            return None
        total += value
    for order in snapshot.open_orders:
        if (order.status in TERMINAL_ORDER_STATUSES or order.side != OrderSide.BUY
                or not order.symbol or order.symbol.strip().upper() not in members):
            continue
        remaining = max((order.qty or 0) - (order.filled_qty or 0), 0)
        if not remaining:
            continue
        if not _finite(order.limit_price) or order.limit_price <= 0:
            return None
        total += remaining * order.limit_price
    return total
