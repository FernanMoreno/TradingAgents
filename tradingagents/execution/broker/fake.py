"""In-memory broker for tests and dry runs."""

from __future__ import annotations

import math
import time

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult, validate_ioc_exit
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    MarketClock,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
    StopSpec,
)
from tradingagents.execution.risk import TERMINAL_ORDER_STATUSES


class FakeBroker:
    # Paper executions follow the Trade Republic session calendar used by the
    # active adapter.
    session_timezone = "Europe/Berlin"

    def __init__(self, cash: float, equity: float, positions: dict[str, float] | None = None,
                 mode: str = "paper", market_open: bool = True, day_pl: float = 0.0,
                 fail_next: str | None = None, next_close: float | None = None,
                 position_prices: dict[str, float] | None = None,
                 account_key: str = "fake-paper",
                 position_costs: dict[str, float] | None = None,
                 position_avg_prices: dict[str, float] | None = None,
                 position_instruments: dict[str, dict[str, str | None]] | None = None,
                 capabilities: ProtectionCapabilities | None = None):
        self.cash = cash
        self.equity = equity
        self.positions = dict(positions or {})
        self.position_prices = dict(position_prices or {})
        self.account_key = account_key
        supplied_costs = position_avg_prices if position_avg_prices is not None else position_costs
        self.position_costs = (dict(supplied_costs) if supplied_costs is not None
                               else dict.fromkeys(self.positions, 100.0))
        self.position_instruments = dict(position_instruments or {})
        self._capabilities = capabilities or ProtectionCapabilities(position_stops=True, native_oto=True, ioc_limit_exit=True)
        self.mode = mode
        self.market_open = market_open
        self.day_pl = day_pl
        # "unknown": the order is placed but the reply is lost; "error": it is rejected.
        self.fail_next = fail_next
        self.next_close = next_close
        self.orders: dict[str, BrokerOrder] = {}
        self._first_fill_groups: set[str] = set()
        self._group_requests: dict[str, tuple] = {}
        self._ioc_requests: dict[str, tuple] = {}
        self.ioc_fill_qty: int = 0
        self.ioc_fill_price: float | None = None

    def snapshot(self) -> BrokerSnapshot:
        return BrokerSnapshot(cash=self.cash, equity=self.equity, day_pl=self.day_pl,
                              positions=dict(self.positions),
                              position_values={symbol: qty * self.position_prices.get(symbol, 100.0)
                                               for symbol, qty in self.positions.items()},
                              open_orders=[order.model_copy(deep=True) for order in self.orders.values()
                                           if order.status not in TERMINAL_ORDER_STATUSES],
                              market_open=self.market_open,
                              account_mode=self.mode, account_key=self.account_key,
                              session_timezone=self.session_timezone,
                              position_instruments=dict(self.position_instruments) or None,
                              instrument_currencies={
                                  symbol: instrument["currency"]
                                  for symbol, instrument in self.position_instruments.items()
                                  if instrument.get("currency")
                              } or None,
                              position_avg_prices=dict(self.position_costs), observed_at=time.time())

    def capabilities(self) -> ProtectionCapabilities:
        return self._capabilities.model_copy()

    def _validate_stop(self, stop: StopSpec) -> StopSpec:
        stop = StopSpec.model_validate(stop.model_dump())
        if stop.account_key != self.account_key or stop.mode != self.mode:
            raise BrokerError("stop account/mode mismatch")
        return stop

    def submit_stop(self, stop: StopSpec) -> BrokerOrder:
        stop = self._validate_stop(stop)
        if not self.capabilities().position_stops:
            raise BrokerError("protection_capability_unsupported: position stops")
        existing = self.orders.get(stop.client_order_id)
        if existing is not None:
            return existing
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated rejection")
        order = BrokerOrder(id=f"fake-{len(self.orders) + 1}", client_order_id=stop.client_order_id,
                            status="accepted", symbol=stop.symbol.strip().upper(), side=OrderSide.SELL,
                            qty=stop.qty, order_type="stop", stop_price=stop.stop_price,
                            time_in_force="gtc", protection_active=True, activated_at=time.time())
        self.orders[stop.client_order_id] = order
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost reply")
        return order

    def _group_request(self, kind, intent, stop, existing_stop_id=None):
        # Freeze venue request fields separately from mutable fill observations.
        return (kind, intent.mode, intent.ticker.strip().upper(), intent.side,
                intent.qty, intent.limit_price, stop.model_dump_json(), existing_stop_id)

    def _group_replay(self, intent, request):
        existing = self.orders.get(intent.client_order_id)
        if existing is not None and self._group_requests.get(intent.client_order_id) != request:
            raise BrokerError("native group client identity/request mismatch")
        return existing

    def submit_protected_entry(self, intent: OrderIntent, stop: StopSpec) -> BrokerOrder:
        if not self.capabilities().first_fill_protected:
            raise BrokerError("protection_capability_unsupported: first-fill protection")
        return self._submit_entry_group(intent, stop, first_fill=True)

    def submit_protected_exit(self, intent: OrderIntent, stop: StopSpec,
                              existing_stop_id: str) -> BrokerOrder:
        if (not self.capabilities().atomic_protected_exit
                or not self.capabilities().position_stops):
            raise BrokerError("protection_capability_unsupported: atomic protected exit")
        stop = self._validate_stop(stop)
        if intent.mode != self.mode:
            raise BrokerError("entry/exit account mode mismatch")
        request = self._group_request("protected_exit", intent, stop, existing_stop_id)
        existing = self._group_replay(intent, request)
        if existing is not None:
            return existing
        previous = next((o for o in self.orders.values() if o.id == existing_stop_id), None)
        symbol = intent.ticker.strip().upper()
        if (intent.side != OrderSide.SELL or intent.qty != stop.qty or symbol != stop.symbol
                or previous is None or not previous.protection_active or previous.symbol != symbol
                or previous.side != OrderSide.SELL or previous.order_type != "stop"
                or previous.time_in_force != "gtc"
                or previous.parent_order_id is not None or previous.legs
                or previous.order_class not in {None, "simple"}
                or any(previous.id == leg.id for order in self.orders.values() for leg in order.legs)
                or previous.status not in {"accepted", "partially_filled"}
                or previous.qty is None or previous.qty - previous.filled_qty != stop.qty
                or previous.stop_price is None or stop.stop_price < previous.stop_price
                or intent.qty > self.positions.get(symbol, 0)
                or intent.client_order_id == stop.client_order_id
                or stop.client_order_id in self.orders):
            raise BrokerError("invalid atomic stop transfer")
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated rejection")
        parent = self.submit_limit(intent)
        parent.order_class = "oco"
        parent.time_in_force = "gtc"
        child = self.submit_stop(stop)
        child.parent_order_id = parent.id
        child.order_class = "oco"
        parent.legs = [child]
        previous.status = "canceled"
        previous.protection_active = False
        self._group_requests[intent.client_order_id] = request
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost reply")
        return parent

    def submit_oto_diagnostic(self, intent: OrderIntent, stop: StopSpec) -> BrokerOrder:
        """Model native OTO for diagnostics; held child does NOT cover partial fills."""
        return self._submit_entry_group(intent, stop, first_fill=False)

    def _submit_entry_group(self, intent, stop, first_fill):
        stop = self._validate_stop(stop)
        if not self.capabilities().native_oto:
            raise BrokerError("protection_capability_unsupported: native OTO")
        if (intent.side != OrderSide.BUY or intent.qty != stop.qty
                or intent.ticker.strip().upper() != stop.symbol.strip().upper()
                or intent.client_order_id == stop.client_order_id):
            raise BrokerError("entry and stop do not match")
        if intent.mode != self.mode:
            raise BrokerError("entry/exit account mode mismatch")
        request = self._group_request("protected_entry" if first_fill else "oto_diagnostic", intent, stop)
        existing = self._group_replay(intent, request)
        if existing is not None:
            return existing
        if stop.client_order_id in self.orders:
            raise BrokerError("stop client order identity already in use")
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated rejection")
        parent = self.submit_limit(intent)
        parent.order_class = "oto"
        parent.time_in_force = "gtc"
        child = BrokerOrder(id=f"fake-{len(self.orders) + 1}", client_order_id=stop.client_order_id,
                            status="held", symbol=stop.symbol.strip().upper(), side=OrderSide.SELL,
                            qty=stop.qty, order_type="stop", stop_price=stop.stop_price,
                            time_in_force="gtc", parent_order_id=parent.id, protection_active=False)
        self.orders[stop.client_order_id] = child
        parent.legs = [child]
        self._group_requests[intent.client_order_id] = request
        if first_fill:
            self._first_fill_groups.add(parent.id)
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost reply")
        return parent

    def fill(self, client_order_id: str, qty: float, price: float,
             at: float | None = None) -> BrokerOrder:
        """Apply an incremental venue fill, including cash, cost and conditional activation."""
        order = self.orders[client_order_id]
        at = time.time() if at is None else at
        if (not math.isfinite(qty) or not math.isfinite(price) or qty <= 0 or price <= 0
                or order.status in TERMINAL_ORDER_STATUSES or order.status == "held"
                or qty > (order.qty or 0) - order.filled_qty):
            raise BrokerError("invalid fill")
        symbol = order.symbol
        holding = self.positions.get(symbol, 0.0)
        if order.side == OrderSide.SELL and qty > holding:
            raise BrokerError("fill would oversell holdings")
        prior_filled = order.filled_qty
        order.filled_qty += qty
        order.filled_avg_price = ((order.filled_avg_price or 0) * prior_filled + price * qty) / order.filled_qty
        order.filled_at = at
        order.status = "filled" if order.filled_qty == order.qty else "partially_filled"
        if order.side == OrderSide.BUY:
            self.position_costs[symbol] = (self.position_costs.get(symbol, 0) * holding + price * qty) / (holding + qty)
            self.positions[symbol] = holding + qty
            self.cash -= price * qty
            for child in order.legs:
                if order.id in self._first_fill_groups or order.status == "filled":
                    child.qty = order.filled_qty
                    child.status = "accepted"
                    child.protection_active = True
                    if child.activated_at is None:
                        child.activated_at = at
        else:
            self.positions[symbol] = holding - qty
            self.cash += price * qty
            if self.positions[symbol] == 0:
                del self.positions[symbol]
                self.position_costs.pop(symbol, None)
            if order.order_class == "oco":
                parent = next((o for o in self.orders.values() if o.id == order.parent_order_id), None)
                siblings = parent.legs if parent is not None else order.legs
                peers = [parent] if parent is not None else siblings
                for peer in peers:
                    if peer is not None:
                        peer.qty = (peer.qty or 0) - qty
                        if peer.qty == peer.filled_qty:
                            peer.status = "canceled"
                            peer.protection_active = False
            if order.order_type == "stop" and order.status == "filled":
                order.protection_active = False
                if order.parent_order_id in self._first_fill_groups:
                    parent = next(o for o in self.orders.values() if o.id == order.parent_order_id)
                    if parent.status not in TERMINAL_ORDER_STATUSES:
                        parent.status = "canceled"
        return order

    def clock(self) -> MarketClock:
        return MarketClock(is_open=self.market_open, next_close=self.next_close)

    def find_order(self, client_order_id: str) -> BrokerOrder | None:
        return self.orders.get(client_order_id)

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder:
        return self._submit_simple(intent, order_type="limit")

    def submit_market(self, intent: OrderIntent) -> BrokerOrder:
        return self._submit_simple(intent, order_type="market")

    def _submit_simple(self, intent: OrderIntent, *, order_type: str) -> BrokerOrder:
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated rejection")
        existing = self.orders.get(intent.client_order_id)
        if existing is not None:
            return existing
        order = BrokerOrder(id=f"fake-{len(self.orders) + 1}",
                            client_order_id=intent.client_order_id, status="accepted",
                            symbol=intent.ticker.strip().upper(), side=intent.side, qty=intent.qty,
                            instrument_isin=intent.instrument_isin,
                            exchange_id=intent.exchange_id,
                            limit_price=intent.limit_price if order_type == "limit" else None,
                            order_type=order_type,
                            time_in_force=("gtc" if intent.entry_protection_mode == "post_fill"
                                           else "gfd" if order_type == "market" else "day"),
                            order_class="simple" if intent.entry_protection_mode == "post_fill" else None,
                            protection_active=False if intent.entry_protection_mode == "post_fill" else None)
        self.orders[intent.client_order_id] = order
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost reply")
        return order

    def submit_ioc_exit(self, intent: OrderIntent) -> BrokerOrder:
        validate_ioc_exit(intent, self.mode)
        if not self.capabilities().ioc_limit_exit:
            raise BrokerError("protection_capability_unsupported: IOC limit exit")
        symbol = intent.ticker.strip().upper()
        request = (intent.mode, symbol, intent.side, intent.qty, intent.limit_price,
                   intent.exit_protection_mode)
        existing = self.orders.get(intent.client_order_id)
        if existing is not None:
            if self._ioc_requests.get(intent.client_order_id) != request:
                raise BrokerError("IOC client identity/request mismatch")
            return existing.model_copy(deep=True)
        reserved = 0.0
        for order in self.snapshot().open_orders:
            if order.symbol == symbol and order.side == OrderSide.SELL:
                if (order.qty is None or not math.isfinite(order.qty)
                        or not math.isfinite(order.filled_qty) or order.filled_qty < 0
                        or order.filled_qty > order.qty):
                    raise BrokerError("unknown SELL reservation")
                reserved += order.qty - order.filled_qty
        holding = self.positions.get(symbol, 0)
        if not math.isfinite(holding) or intent.qty > holding - reserved:
            raise BrokerError("IOC exit would oversell reserved holdings")
        fill_qty = self.ioc_fill_qty
        fill_price = self.ioc_fill_price if self.ioc_fill_price is not None else intent.limit_price
        if (type(fill_qty) is not int or not 0 <= fill_qty <= intent.qty
                or not math.isfinite(fill_price) or fill_price < intent.limit_price):
            raise BrokerError("invalid configured IOC fill")
        failure, self.fail_next = self.fail_next, None
        if failure == "error":
            raise BrokerError("simulated IOC rejection")
        order = BrokerOrder(id=f"fake-{len(self.orders) + 1}",
                            client_order_id=intent.client_order_id, status="accepted",
                            symbol=symbol, side=intent.side, qty=intent.qty,
                            limit_price=intent.limit_price, order_type="limit",
                            time_in_force="ioc", order_class="simple", protection_active=False)
        self.orders[intent.client_order_id] = order
        self._ioc_requests[intent.client_order_id] = request
        if fill_qty:
            self.fill(intent.client_order_id, fill_qty, fill_price)
        if order.status != "filled":
            order.status = "canceled"
            order.canceled_at = time.time()
        if failure == "unknown":
            raise BrokerUnknownResult("simulated lost IOC reply")
        return order.model_copy(deep=True)

    def cancel(self, order_id: str) -> None:
        for order in self.orders.values():
            if order.id == order_id and order.status not in TERMINAL_ORDER_STATUSES:
                order.status = "canceled"
                order.canceled_at = time.time()
                order.protection_active = False
                for child in order.legs:
                    if child.status == "held":
                        child.status = "canceled"
                        child.canceled_at = order.canceled_at
                        child.protection_active = False
