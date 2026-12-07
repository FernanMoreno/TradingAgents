"""Local Trade Republic-shaped service backed only by a simulation scenario."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from tradingagents.dataflows.traderepublic_market_data import (
    calculate_indicators,
    candles_to_frame,
)
from tradingagents.execution.broker.traderepublic.models import (
    AccountSnapshot,
    Candle as TRCandle,
    InstrumentIdentity,
    MoneyAmount,
    OrderSnapshot,
    PositionSnapshot,
    QuoteSnapshot,
    WatchlistSnapshot,
)
from tradingagents.simulation.scenario import Instrument, Scenario, SimulationError, load_scenario

_CENT = Decimal("0.01")
_BPS = Decimal("10000")
_PRICE_QUANTUM = Decimal("0.00000001")
_RANGES = {"1d", "5d", "1m", "3m", "1y", "max"}
_ASSET_TYPES = {"stock", "fund", "derivative", "crypto", "bond"}
_ACTIVE_ORDER_STATES = {"open", "partially_filled"}


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _price(value: Decimal) -> Decimal:
    return value.quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP)


def _json(model) -> dict[str, Any]:
    return model.model_dump(mode="json")


class SimulatedTradeRepublicService:
    """Implements the current TR service methods without live resources.

    Account and order state is scoped to this instance and protected by a lock.
    Creating a new service reloads the scenario's starting balances.
    """

    def __init__(self, scenario_path: str | Path, *, blind: bool = False):
        self.scenario: Scenario = load_scenario(scenario_path)
        self.blind = blind
        self.source = "trade_republic" if blind else "simulation"
        self._lock = RLock()
        self._identity_by_symbol: dict[str, InstrumentIdentity] = {}
        self._symbol_by_identity: dict[tuple[str, str], str] = {}
        for symbol, instrument in self.scenario.instruments.items():
            required = (
                instrument.isin,
                instrument.exchange_id,
                instrument.ticker,
                instrument.name,
                instrument.asset_type,
            )
            if any(value is None for value in required):
                raise SimulationError(
                    f"instrument {symbol} needs complete Trade Republic identity metadata for MCP simulation"
                )
            if instrument.asset_type not in _ASSET_TYPES:
                raise SimulationError(f"instrument {symbol} has an unsupported asset_type")
            try:
                identity = InstrumentIdentity(
                    isin=instrument.isin,
                    exchange_id=instrument.exchange_id,
                    ticker=instrument.ticker,
                    name=instrument.name,
                    currency=instrument.currency,
                    data_symbol=instrument.data_symbol or instrument.symbol,
                )
            except ValidationError:
                raise SimulationError(
                    f"instrument {symbol} has invalid Trade Republic identity metadata"
                ) from None
            key = identity.isin, identity.exchange_id
            if key in self._symbol_by_identity:
                raise SimulationError("scenario maps a Trade Republic identity more than once")
            self._identity_by_symbol[symbol] = identity
            self._symbol_by_identity[key] = symbol

        self._cash = _money(self.scenario.initial_cash)
        self._positions = {
            symbol: qty for symbol, qty in self.scenario.initial_positions.items() if qty > 0
        }
        self._average_cost = {
            symbol: self.scenario.initial_prices[symbol] for symbol in self._positions
        }
        self._orders: dict[str, dict[str, Any]] = {}
        self._next_order_number = 1
        self._as_of = max(
            candle.when
            for instrument in self.scenario.instruments.values()
            for candle in instrument.candles
        )

    def _resolve(
        self, isin: str, exchange_id: str | None = None
    ) -> tuple[str, Instrument, InstrumentIdentity]:
        if not isinstance(isin, str) or not isin.strip():
            raise ValueError("a simulated instrument ISIN is required")
        normalized_isin = isin.strip().upper()
        if exchange_id is None:
            matches = [
                (key, symbol)
                for key, symbol in self._symbol_by_identity.items()
                if key[0] == normalized_isin
            ]
            if len(matches) != 1:
                raise ValueError("simulated instrument is missing or its listing is ambiguous")
            ((identity_key, symbol),) = matches
        else:
            if not isinstance(exchange_id, str) or not exchange_id.strip():
                raise ValueError("a simulated exchange id is required")
            identity_key = normalized_isin, exchange_id.strip().upper()
            symbol = self._symbol_by_identity.get(identity_key)
            if symbol is None:
                raise ValueError("simulated instrument or listing was not found")
        return symbol, self.scenario.instruments[symbol], self._identity_by_symbol[symbol]

    def _last_bar(self, instrument: Instrument):
        return instrument.candles[-1]

    def _opaque_id(self, prefix: str, sequence: int) -> str:
        return str(uuid4()) if self.blind else f"{prefix}-{sequence:06d}"

    def _identity_values(self, identity: InstrumentIdentity) -> dict[str, Any]:
        values = _json(identity)
        values["source"] = self.source
        return values

    def _quote_model(self, instrument: Instrument, identity: InstrumentIdentity) -> QuoteSnapshot:
        bar = self._last_bar(instrument)
        half_spread = self.scenario.fill_model["spread_bps"] / (Decimal("2") * _BPS)
        bid = _price(bar.close * (Decimal("1") - half_spread))
        ask = _price(bar.close * (Decimal("1") + half_spread))
        if bid <= 0:
            bid = _PRICE_QUANTUM
        return QuoteSnapshot(
            instrument=identity,
            bid=bid,
            ask=max(ask, bid),
            last=bar.close,
            observed_at=bar.when,
            source=self.source,
        )

    def _quote_values(self, instrument: Instrument, identity: InstrumentIdentity) -> dict[str, Any]:
        values = _json(self._quote_model(instrument, identity))
        values["instrument"] = self._identity_values(identity)
        return values

    def _slippage_price(self, side: str, reference: Decimal) -> Decimal:
        slippage = self.scenario.fill_model["slippage_bps"] / _BPS
        factor = Decimal("1") + slippage if side == "buy" else Decimal("1") - slippage
        return _price(reference * factor)

    def _commission(self, gross: Decimal) -> Decimal:
        return _money(
            self.scenario.fill_model["commission_fixed"]
            + gross * self.scenario.fill_model["commission_bps"] / _BPS
        )

    def _reserved_cash(self) -> Decimal:
        reserved = Decimal("0")
        for order in self._orders.values():
            if order["side"] != "buy" or order["status"] not in _ACTIVE_ORDER_STATES:
                continue
            remaining = order["quantity"] - order["filled_quantity"]
            if remaining <= 0:
                continue
            if order["order_type"] == "limit":
                reserve_price = order["limit_price"]
            else:
                instrument = self.scenario.instruments[order["symbol"]]
                identity = self._identity_by_symbol[order["symbol"]]
                reserve_price = self._slippage_price(
                    "buy", self._quote_model(instrument, identity).ask
                )
            gross = _money(reserve_price * remaining)
            reserved += gross + self._commission(gross)
        return _money(reserved)

    def _reserved_position(self, symbol: str) -> int:
        return sum(
            order["quantity"] - order["filled_quantity"]
            for order in self._orders.values()
            if order["symbol"] == symbol
            and order["side"] == "sell"
            and order["status"] in _ACTIVE_ORDER_STATES
        )

    def account_snapshot(self) -> dict[str, Any]:
        with self._lock:
            positions = []
            market_value = Decimal("0")
            for symbol, quantity in sorted(self._positions.items()):
                instrument = self.scenario.instruments[symbol]
                identity = self._identity_by_symbol[symbol]
                mark = self._last_bar(instrument).close
                value = _money(mark * quantity)
                market_value += value
                positions.append(
                    _json(
                        PositionSnapshot(
                            instrument=identity,
                            quantity=Decimal(quantity),
                            current_value=MoneyAmount(
                                amount=value, currency=self.scenario.currency
                            ),
                            average_price=MoneyAmount(
                                amount=_price(self._average_cost[symbol]),
                                currency=self.scenario.currency,
                            ),
                        )
                    )
                )
            total_cash = MoneyAmount(amount=self._cash, currency=self.scenario.currency)
            available = MoneyAmount(
                amount=max(Decimal("0"), _money(self._cash - self._reserved_cash())),
                currency=self.scenario.currency,
            )
            equity = MoneyAmount(
                amount=_money(self._cash + market_value), currency=self.scenario.currency
            )
            open_orders = [
                self._order_snapshot(order)
                for order in self._orders.values()
                if order["status"] in _ACTIVE_ORDER_STATES
            ]
            snapshot = AccountSnapshot(
                available_cash=available,
                total_cash=total_cash,
                positions=[PositionSnapshot.model_validate(item) for item in positions],
                orders=open_orders,
                observed_at=self._as_of,
                account_key=None if self.blind else f"simulation-{self.scenario.fingerprint[:12]}",
                equity=equity,
                day_pl=None,
                source=self.source,
            )
            return _json(snapshot)

    def watchlists(self) -> list[dict[str, Any]]:
        favorites = [
            self._identity_by_symbol[symbol]
            for symbol, instrument in sorted(self.scenario.instruments.items())
            if instrument.favorite
        ]
        if not favorites:
            return []
        watchlist = _json(
            WatchlistSnapshot(
                id="favorites" if self.blind else "simulation-favorites",
                name=f"{self.scenario.name} favorites",
                items=favorites,
            )
        )
        watchlist["source"] = self.source
        watchlist["items"] = [self._identity_values(identity) for identity in favorites]
        return [watchlist]

    def search(
        self, query: str, *, asset_type: str = "stock", page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip() or asset_type not in _ASSET_TYPES:
            raise ValueError("simulated search query or asset type is invalid")
        if (
            type(page) is not int
            or page < 1
            or type(page_size) is not int
            or not 1 <= page_size <= 100
        ):
            raise ValueError("simulated search pagination is invalid")
        needle = query.strip().casefold()
        matches = []
        for symbol, instrument in sorted(self.scenario.instruments.items()):
            identity = self._identity_by_symbol[symbol]
            if instrument.asset_type != asset_type:
                continue
            fields = (
                symbol,
                identity.isin,
                identity.ticker,
                identity.name or "",
                identity.data_symbol or "",
            )
            if any(needle in field.casefold() for field in fields):
                matches.append(identity)
        start = (page - 1) * page_size
        return [self._identity_values(identity) for identity in matches[start : start + page_size]]

    def instrument(self, isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        _symbol, _instrument, identity = self._resolve(isin, exchange_id)
        return self._identity_values(identity)

    def quote(self, isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        return self._quote_values(instrument, identity)

    @staticmethod
    def _range_start(range_: str, end: datetime) -> datetime | None:
        days = {"1d": 1, "5d": 5, "1m": 31, "3m": 92, "1y": 366}
        if range_ not in {*days, "max"}:
            raise ValueError("unsupported simulated candle range")
        return None if range_ == "max" else end - timedelta(days=days[range_])

    def _selected_candles(self, instrument: Instrument, range_: str) -> list[TRCandle]:
        end = self._last_bar(instrument).when
        start = self._range_start(range_, end)
        selected = [bar for bar in instrument.candles if start is None or bar.when >= start]
        if not selected:
            selected = [self._last_bar(instrument)]
        return [
            TRCandle(
                timestamp=bar.when,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=Decimal(bar.volume),
                source=self.source,
            )
            for bar in selected
        ]

    def candles(
        self, isin: str, *, range_: str = "1y", exchange_id: str | None = None
    ) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        candles = self._selected_candles(instrument, range_)
        return {
            "instrument": self._identity_values(identity),
            "source": self.source,
            "as_of": candles[-1].timestamp.isoformat(),
            "candles": [_json(candle) for candle in candles],
            "count": len(candles),
        }

    def analyze(
        self,
        isin: str,
        indicators: list[str],
        *,
        range_: str = "1y",
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        candles = self._selected_candles(instrument, range_)
        frame = candles_to_frame(identity, candles)
        frame.attrs["source"] = self.source
        return calculate_indicators(frame, indicators)

    def _order_snapshot(self, order: dict[str, Any]) -> OrderSnapshot:
        return OrderSnapshot(
            order_id=order["order_id"],
            status=order["status"],
            instrument=self._identity_by_symbol[order["symbol"]],
            side=order["side"],
            quantity=Decimal(order["quantity"]),
            filled_quantity=Decimal(order["filled_quantity"]),
            order_type=order["order_type"],
            limit_price=order["limit_price"],
            order_class="simple",
            client_process_id=order["client_process_id"],
        )

    def orders(self, *, include_terminated: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                order
                for order in self._orders.values()
                if include_terminated or order["status"] in _ACTIVE_ORDER_STATES
            ]
            snapshots = [_json(self._order_snapshot(order)) for order in rows]
            for snapshot in snapshots:
                snapshot["source"] = self.source
            return snapshots

    def _preview_locked(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: float | None,
    ) -> dict[str, Any]:
        symbol, instrument, identity = self._resolve(isin, exchange_id)
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("quantity must be a positive whole number")
        if order_type not in {"market", "limit"}:
            raise ValueError("only market and limit orders are supported")
        if order_type == "limit":
            if (
                limit_price is None
                or not Decimal(str(limit_price)).is_finite()
                or Decimal(str(limit_price)) <= 0
            ):
                raise ValueError("a positive limit_price is required for a limit order")
            limit = _price(Decimal(str(limit_price)))
        else:
            if limit_price is not None and (
                not Decimal(str(limit_price)).is_finite() or Decimal(str(limit_price)) <= 0
            ):
                raise ValueError("market price bound must be finite and positive")
            limit = _price(Decimal(str(limit_price))) if limit_price is not None else None

        quote = self._quote_model(instrument, identity)
        reference = quote.ask if side == "buy" else quote.bid
        expected = self._slippage_price(side, reference)
        gate_ok, reason = True, "approved"
        if order_type == "market" and limit is not None:
            if side == "buy" and expected > limit:
                gate_ok, reason = False, "market_price_above_bound"
            elif side == "sell" and expected < limit:
                gate_ok, reason = False, "market_price_below_bound"

        if gate_ok and side == "buy":
            budget_price = limit if order_type == "limit" and limit is not None else expected
            gross = _money(budget_price * quantity)
            required = gross + self._commission(gross)
            if required + self._reserved_cash() > self._cash:
                gate_ok, reason = False, "insufficient_cash"
        elif gate_ok and side == "sell":
            available = self._positions.get(symbol, 0) - self._reserved_position(symbol)
            if quantity > available:
                gate_ok, reason = False, "insufficient_position"

        reference_price = _price(reference)
        now = self._as_of
        intent_id = self._opaque_id("sim-intent", self._next_order_number)
        intent = {
            "intent_id": intent_id,
            "client_order_id": intent_id,
            "run_id": "portfolio" if self.blind else f"simulation-{self.scenario.fingerprint[:12]}",
            "ticker": identity.data_symbol or identity.ticker,
            "instrument_isin": identity.isin,
            "exchange_id": identity.exchange_id,
            "trade_date": now.date().isoformat(),
            "execution_date": now.date().isoformat(),
            "side": side,
            "qty": quantity,
            "order_type": order_type,
            "limit_price": float(limit or reference_price),
            "reference_price": float(reference_price),
            "stop_loss_price": None,
            "rating": "Buy" if side == "buy" else "Sell",
            "sizing_source": "tr_request_order" if self.blind else "simulated_order_request",
            "mode": "live" if self.blind else "paper",
        }
        preview = {
            "gate": {
                "ok": gate_ok,
                "reason": reason,
                "approved_quantity": quantity if gate_ok else 0,
            },
            "intent": intent,
            "quote": {
                "bid": str(quote.bid),
                "ask": str(quote.ask),
                "last": str(quote.last) if quote.last is not None else None,
                "currency": identity.currency,
                "source": self.source,
                "observed_at": quote.observed_at.isoformat(),
            },
            "snapshot_at": self._as_of.isoformat(),
        }
        if not self.blind:
            preview["simulated"] = True
        return preview

    def preview_order(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str = "limit",
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._preview_locked(
                isin=isin,
                exchange_id=exchange_id,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
            )

    def request_order(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str = "limit",
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            preview = self._preview_locked(
                isin=isin,
                exchange_id=exchange_id,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
            )
            if not preview["gate"]["ok"]:
                result = {
                    "state": "rejected_by_gate",
                    "reason": preview["gate"]["reason"],
                    **preview,
                }
                if not self.blind:
                    result["simulated"] = True
                return result

            symbol, instrument, identity = self._resolve(isin, exchange_id)
            quote = self._quote_model(instrument, identity)
            base_price = quote.ask if side == "buy" else quote.bid
            execution_price = self._slippage_price(side, base_price)
            effective_limit = Decimal(str(limit_price)) if order_type == "limit" else None
            marketable = True
            if effective_limit is not None:
                marketable = (
                    execution_price <= effective_limit
                    if side == "buy"
                    else execution_price >= effective_limit
                )

            order_id = self._opaque_id("sim-order", self._next_order_number)
            client_order_id = self._opaque_id("sim-client", self._next_order_number)
            capacity = int(
                Decimal(self._last_bar(instrument).volume)
                * self.scenario.fill_model["max_participation_pct"]
            )
            filled_quantity = min(quantity, capacity) if marketable else 0
            if order_type == "market" and capacity == 0:
                self._next_order_number += 1
                order = {
                    "order_id": order_id,
                    "client_process_id": client_order_id,
                    "symbol": symbol,
                    "side": side,
                    "quantity": quantity,
                    "filled_quantity": 0,
                    "order_type": order_type,
                    "limit_price": None,
                    "status": "rejected",
                    "fill_price": None,
                    "fees": Decimal("0"),
                    "slippage_cost": Decimal("0"),
                }
                self._orders[order_id] = order
                result = {
                    "state": "rejected",
                    "reason": "no_liquidity" if self.blind else "no_simulated_liquidity",
                    "intent_id": preview["intent"]["intent_id"],
                    "client_order_id": client_order_id,
                    "ticker": identity.ticker,
                    "side": side,
                    "quantity": quantity,
                    "order_type": order_type,
                    "filled_quantity": 0,
                }
                if not self.blind:
                    result["order_id"] = order_id
                    result["simulated"] = True
                    result["approval"] = "simulation only; no live approval or dispatch"
                return result

            gross = _money(execution_price * filled_quantity)
            fee = self._commission(gross) if filled_quantity else Decimal("0")
            slippage_cost = _money(abs(execution_price - base_price) * filled_quantity)
            if filled_quantity:
                if side == "buy":
                    old_quantity = self._positions.get(symbol, 0)
                    old_cost = self._average_cost.get(symbol, Decimal("0"))
                    self._cash = _money(self._cash - gross - fee)
                    new_quantity = old_quantity + filled_quantity
                    self._positions[symbol] = new_quantity
                    self._average_cost[symbol] = (old_cost * old_quantity + gross + fee) / Decimal(
                        new_quantity
                    )
                else:
                    old_quantity = self._positions[symbol]
                    self._cash = _money(self._cash + gross - fee)
                    remaining = old_quantity - filled_quantity
                    if remaining:
                        self._positions[symbol] = remaining
                    else:
                        self._positions.pop(symbol, None)
                        self._average_cost.pop(symbol, None)

            status = (
                "open"
                if filled_quantity == 0
                else "filled"
                if filled_quantity == quantity
                else "partially_filled"
            )
            order = {
                "order_id": order_id,
                "client_process_id": client_order_id,
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "filled_quantity": filled_quantity,
                "order_type": order_type,
                "limit_price": effective_limit,
                "status": status,
                "fill_price": execution_price if filled_quantity else None,
                "fees": fee,
                "slippage_cost": slippage_cost,
            }
            self._orders[order_id] = order
            self._next_order_number += 1
            result = {
                "state": status,
                "reason": (
                    "filled"
                    if self.blind and filled_quantity
                    else "simulated_fill"
                    if filled_quantity
                    else "limit_not_marketable"
                ),
                "intent_id": preview["intent"]["intent_id"],
                "client_order_id": client_order_id,
                "ticker": identity.ticker,
                "side": side,
                "quantity": quantity,
                "order_type": order_type,
                "price_bound": float(effective_limit or execution_price),
                "reference_price": float(base_price),
                "filled_quantity": filled_quantity,
                "fill_price": float(execution_price) if filled_quantity else None,
                "fees": float(fee),
                "slippage_cost": float(slippage_cost),
            }
            if not self.blind:
                result["order_id"] = order_id
                result["simulated"] = True
                result["approval"] = "simulation only; no live approval or dispatch"
            return result
