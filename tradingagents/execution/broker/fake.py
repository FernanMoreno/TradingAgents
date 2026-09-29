"""In-memory broker for tests and dry runs."""

from __future__ import annotations

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, MarketClock, OrderIntent


class FakeBroker:
    def __init__(self, cash: float, equity: float, positions: dict[str, float] | None = None,
                 mode: str = "paper", market_open: bool = True, day_pl: float = 0.0,
                 fail_next: str | None = None, next_close: float | None = None):
        self.cash = cash
        self.equity = equity
        self.positions = dict(positions or {})
        self.mode = mode
        self.market_open = market_open
        self.day_pl = day_pl
        # "unknown": the order is placed but the reply is lost; "error": it is rejected.
        self.fail_next = fail_next
        self.next_close = next_close
        self.orders: dict[str, BrokerOrder] = {}

    def snapshot(self) -> BrokerSnapshot:
        return BrokerSnapshot(cash=self.cash, equity=self.equity, day_pl=self.day_pl,
                              positions=dict(self.positions), market_open=self.market_open,
                              account_mode=self.mode)

    def clock(self) -> MarketClock:
        return MarketClock(is_open=self.market_open, next_close=self.next_close)

    def find_order(self, client_order_id: str) -> BrokerOrder | None:
        return self.orders.get(client_order_id)

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder:
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated rejection")
        existing = self.orders.get(intent.client_order_id)
        if existing is not None:
            return existing
        order = BrokerOrder(id=f"fake-{len(self.orders) + 1}",
                            client_order_id=intent.client_order_id, status="accepted")
        self.orders[intent.client_order_id] = order
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost reply")
        return order

    def cancel(self, order_id: str) -> None:
        for order in self.orders.values():
            if order.id == order_id:
                order.status = "canceled"
