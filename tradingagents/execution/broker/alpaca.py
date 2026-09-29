"""Alpaca adapter over ``alpaca-py`` (optional extra ``tradingagents[execution]``).

The SDK is imported lazily so the base install and the test suite do not need
it; tests inject a stand-in client and request factory.
"""

from __future__ import annotations

import re

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult, ModeMismatch
from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, MarketClock, OrderIntent

# US equity symbols only: letters, optionally a class suffix (BRK.B). Rejects
# crypto pairs (BTC/USD) and OCC option symbols.
_EQUITY_SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
_NETWORK_ERRORS = (ConnectionError, TimeoutError, OSError)


def _default_client(api_key: str, secret_key: str, paper: bool):
    from alpaca.trading.client import TradingClient

    return TradingClient(api_key, secret_key, paper=paper)


def _default_request_factory(**kwargs):
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest

    kwargs["side"] = OrderSide.BUY if kwargs["side"] == "buy" else OrderSide.SELL
    kwargs["time_in_force"] = TimeInForce.DAY
    return LimitOrderRequest(**kwargs)


class AlpacaBroker:
    def __init__(self, paper: bool, api_key: str | None = None, secret_key: str | None = None,
                 client=None, request_factory=None):
        self.paper = paper
        self.client = client or _default_client(api_key, secret_key, paper)
        self._request = request_factory or _default_request_factory

    def snapshot(self) -> BrokerSnapshot:
        account = self.client.get_account()
        # Alpaca paper account numbers start with "PA"; a live key on a paper
        # config (or the reverse) must never trade.
        account_mode = "paper" if str(account.account_number).startswith("PA") else "live"
        if account_mode != ("paper" if self.paper else "live"):
            raise ModeMismatch(f"configured {'paper' if self.paper else 'live'} but account is {account_mode}")
        equity = float(account.equity)
        positions = {p.symbol.upper(): float(p.qty) for p in self.client.get_all_positions()}
        return BrokerSnapshot(
            cash=float(account.cash), equity=equity,
            day_pl=equity - float(account.last_equity),
            positions=positions, market_open=bool(self.client.get_clock().is_open),
            account_mode=account_mode,
        )

    def clock(self) -> MarketClock:
        clock = self.client.get_clock()
        next_close = getattr(clock, "next_close", None)
        return MarketClock(is_open=bool(clock.is_open),
                           next_close=next_close.timestamp() if next_close else None)

    def find_order(self, client_order_id: str) -> BrokerOrder | None:
        try:
            order = self.client.get_order_by_client_id(client_order_id)
        except Exception:  # the SDK raises an APIError subclass for 404
            return None
        return self._to_order(order)

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder:
        symbol = intent.ticker.strip().upper()
        if not _EQUITY_SYMBOL.match(symbol):
            raise ValueError(f"{intent.ticker!r} is not a US equity symbol")
        request = self._request(symbol=symbol, qty=intent.qty, side=intent.side.value,
                                limit_price=round(intent.limit_price, 2),
                                client_order_id=intent.client_order_id)
        try:
            return self._to_order(self.client.submit_order(order_data=request))
        except _NETWORK_ERRORS as exc:
            raise BrokerUnknownResult(str(exc)) from exc
        except Exception as exc:
            raise BrokerError(str(exc)) from exc

    def cancel(self, order_id: str) -> None:
        self.client.cancel_order_by_id(order_id)

    @staticmethod
    def _to_order(order) -> BrokerOrder:
        return BrokerOrder(id=str(order.id), client_order_id=str(order.client_order_id),
                           status=str(getattr(order.status, "value", order.status)),
                           filled_qty=float(order.filled_qty or 0))
