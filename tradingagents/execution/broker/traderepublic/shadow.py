"""Durable paper broker driven only by read-only Trade Republic market data."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.execution.broker.port import BrokerError, BrokerNotSent
from tradingagents.execution.broker.traderepublic.models import valid_isin
from tradingagents.execution.models import (
    TERMINAL_ORDER_STATUSES,
    BrokerOrder,
    BrokerSnapshot,
    MarketClock,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
    StopSpec,
)

_ACTIVE = frozenset({"new", "accepted", "open", "partially_filled"})


def _positive(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"shadow {label} must be finite and positive")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"shadow {label} must be finite and positive")
    return number


def _epoch(value: Any) -> float:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("shadow quote timestamp is invalid") from None
    else:
        return _positive(value, "quote timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("shadow quote timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).timestamp()


class ShadowTradeRepublicBroker:
    """Simulate fills against fresh live quotes; never construct live order paths."""

    session_timezone = "Europe/Berlin"
    assumptions_version = "shadow-fill-v1"

    def __init__(
        self,
        *,
        store,
        account_key: str,
        initial_cash: float,
        currency: str,
        market_data,
        quote_fresh_seconds: float = 15,
        slippage_bps: float = 0,
        fee_per_order: float = 0,
        partial_fill_probability: float = 0,
        partial_fill_fraction: float = 0.5,
        scenario_seed: str = "default",
        now=time.time,
    ):
        if (not isinstance(account_key, str) or not account_key.startswith("shadow:")
                or len(account_key) > 160):
            raise ValueError("shadow account key must use the isolated shadow namespace")
        initial_cash = _positive(initial_cash, "initial cash")
        if not isinstance(currency, str) or len(currency.strip()) != 3 or not currency.strip().isalpha():
            raise ValueError("shadow account currency is invalid")
        self._validate_bound(quote_fresh_seconds, "quote freshness", minimum=0, exclusive=True)
        self._validate_bound(slippage_bps, "slippage", minimum=0)
        self._validate_bound(fee_per_order, "fee", minimum=0)
        self._validate_bound(partial_fill_probability, "partial fill probability", minimum=0)
        self._validate_bound(partial_fill_fraction, "partial fill fraction", minimum=0, exclusive=True)
        if partial_fill_probability > 1 or partial_fill_fraction >= 1:
            raise ValueError("shadow partial fill policy is outside its bounds")
        if not isinstance(scenario_seed, str) or not scenario_seed or len(scenario_seed) > 160:
            raise ValueError("shadow scenario seed is invalid")
        if not callable(getattr(market_data, "clock", None)):
            raise ValueError("shadow requires a read-only market clock")

        self.store = store
        self.account_key = account_key
        self.currency = currency.strip().upper()
        self.market_data = market_data
        self.quote_fresh_seconds = float(quote_fresh_seconds)
        self.slippage_bps = float(slippage_bps)
        self.fee_per_order = float(fee_per_order)
        self.partial_fill_probability = float(partial_fill_probability)
        self.partial_fill_fraction = float(partial_fill_fraction)
        self.scenario_seed = scenario_seed
        self._now = now
        self._live_quotes: dict[tuple[str, str], dict[str, Any]] = {}
        created_at = float(self._now())
        with self.store.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO shadow_accounts(account_key,currency,cash,created_at,updated_at,"
                "initial_cash,day_date,day_start_equity) VALUES(?,?,?,?,?,?,?,?)",
                (self.account_key, self.currency, initial_cash, created_at, created_at,
                 initial_cash,
                 datetime.fromtimestamp(created_at, ZoneInfo(self.session_timezone)).date().isoformat(),
                 initial_cash),
            )
            row = conn.execute(
                "SELECT currency FROM shadow_accounts WHERE account_key=?", (self.account_key,),
            ).fetchone()
            if row["currency"] != self.currency:
                raise ValueError("shadow account currency is immutable")

    @staticmethod
    def _validate_bound(value, label, *, minimum, exclusive=False):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < minimum
                or (exclusive and value == minimum)):
            relation = "positive" if exclusive else "non-negative"
            raise ValueError(f"shadow {label} must be finite and {relation}")

    def _clock(self, exchange_id: str) -> MarketClock:
        value = self.market_data.clock(exchange_id)
        if isinstance(value, MarketClock):
            return value
        if isinstance(value, dict) and type(value.get("is_open")) is bool:
            return MarketClock(is_open=value["is_open"], next_close=value.get("next_close"))
        raise BrokerError("shadow market clock is unavailable")

    def clock(self) -> MarketClock:
        return self._clock("LSX")

    def market_open_for(self, intent: OrderIntent) -> bool:
        if not intent.instrument_isin or not intent.exchange_id:
            return False
        quote = self._live_quotes.get((intent.instrument_isin, intent.exchange_id))
        return bool(
            quote is not None and quote.get("market_open") is True
            and quote.get("currency") == self.currency
            and self._quote_age(quote) <= self.quote_fresh_seconds
        )

    @staticmethod
    def capabilities() -> ProtectionCapabilities:
        return ProtectionCapabilities(position_stops=True, single_order_exit=True)

    def _order_from_row(self, row) -> BrokerOrder:
        return BrokerOrder.model_validate(json.loads(row["body"])["order"])

    def _load_order(self, conn, client_order_id: str):
        return conn.execute(
            "SELECT * FROM shadow_orders WHERE account_key=? AND client_order_id=?",
            (self.account_key, client_order_id),
        ).fetchone()

    def _create_order(self, intent: OrderIntent, *, order_type: str,
                      stop_price: float | None = None) -> BrokerOrder:
        intent = OrderIntent.model_validate(intent.model_dump())
        if (intent.mode != "paper" or intent.qty <= 0 or not intent.instrument_isin
                or not intent.exchange_id or not intent.instrument_currency):
            raise BrokerError("shadow order requires paper mode and exact listing identity")
        if order_type in {"limit", "market"} and intent.order_type != order_type:
            raise BrokerError("shadow order type does not match the execution method")
        if intent.instrument_currency.upper() != self.currency:
            raise BrokerError("shadow currency mismatch; FX conversion is unavailable")
        if not intent.client_order_id.strip():
            raise BrokerError("shadow client order identity is missing")
        request = {
            "client_order_id": intent.client_order_id,
            "ticker": intent.ticker.strip().upper(),
            "isin": intent.instrument_isin.upper(),
            "exchange_id": intent.exchange_id.upper(),
            "currency": intent.instrument_currency.upper(),
            "side": intent.side.value,
            "quantity": int(intent.qty),
            "intent_id": intent.intent_id,
            "decision_id": intent.decision_id,
            "mandate_id": intent.mandate_id,
            "order_type": order_type,
            "limit_price": float(intent.limit_price) if order_type == "limit" else None,
            "stop_price": float(stop_price) if stop_price is not None else None,
            "time_in_force": "gtc" if order_type == "stop" else "gfd" if order_type == "market" else "day",
        }
        request_hash = hashlib.sha256(json.dumps(
            request, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        order_id = "shadow-" + hashlib.sha256(
            f"{self.account_key}\0{intent.client_order_id}".encode(),
        ).hexdigest()[:32]
        at = float(self._now())
        order = BrokerOrder(
            id=order_id,
            client_order_id=intent.client_order_id,
            status="accepted",
            symbol=request["ticker"],
            instrument_isin=request["isin"],
            exchange_id=request["exchange_id"],
            side=intent.side,
            qty=float(intent.qty),
            limit_price=request["limit_price"],
            order_type=order_type,
            stop_price=request["stop_price"],
            time_in_force=request["time_in_force"],
            order_class="simple",
        )
        body = {
            "order": order.model_dump(mode="json"),
            "request_hash": request_hash,
            "request": request,
            "fees": 0.0,
            "assumptions_version": self.assumptions_version,
            "created_at": at,
        }
        with self.store.connect() as conn:
            row = self._load_order(conn, intent.client_order_id)
            if row is not None:
                existing = json.loads(row["body"])
                if existing["request_hash"] != request_hash:
                    raise BrokerError("shadow client order identity/request mismatch")
                return BrokerOrder.model_validate(existing["order"])
            conn.execute(
                "INSERT INTO shadow_orders(account_key,client_order_id,order_id,state,body) "
                "VALUES(?,?,?,?,?)",
                (self.account_key, intent.client_order_id, order_id, order.status,
                 json.dumps(body, sort_keys=True, allow_nan=False)),
            )
        return order

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder:
        return self._create_order(intent, order_type="limit")

    def submit_market(self, intent: OrderIntent) -> BrokerOrder:
        intent = OrderIntent.model_validate(intent.model_dump())
        if (intent.mode != "paper" or intent.order_type != "market"
                or not intent.instrument_isin or not intent.exchange_id
                or not intent.instrument_currency):
            raise BrokerError("shadow market order requires paper mode and exact listing identity")
        if intent.instrument_currency.upper() != self.currency:
            raise BrokerError("shadow currency mismatch; FX conversion is unavailable")
        existing = self.find_order(intent.client_order_id)
        if existing is not None and existing.status in TERMINAL_ORDER_STATUSES:
            return self._create_order(intent, order_type="market")
        identity = (intent.instrument_isin, intent.exchange_id)
        quote = self._live_quotes.get(identity)
        if (quote is None or quote.get("market_open") is not True
                or self._quote_age(quote) > self.quote_fresh_seconds):
            if existing is not None:
                return self._create_order(intent, order_type="market")
            raise BrokerNotSent("shadow market order has no fresh quote")
        order = self._create_order(intent, order_type="market")
        self.on_quote(
            isin=order.instrument_isin,
            exchange_id=order.exchange_id,
            currency=quote["currency"],
            bid=quote["bid"],
            ask=quote["ask"],
            last=quote["last"],
            observed_at=quote["observed_at"],
        )
        return self.find_order(intent.client_order_id) or order

    def submit_ioc_exit(self, intent: OrderIntent) -> BrokerOrder:
        raise BrokerError("shadow IOC protocol is unsupported")

    def submit_stop(self, stop: StopSpec) -> BrokerOrder:
        stop = StopSpec.model_validate(stop.model_dump())
        if (stop.mode != "paper" or stop.account_key != self.account_key
                or not stop.instrument_isin or not stop.exchange_id):
            raise BrokerError("shadow stop requires an exact paper listing")
        if (stop.symbol.strip().upper() != stop.symbol or stop.qty <= 0):
            raise BrokerError("shadow stop identity is invalid")
        identity = (stop.instrument_isin, stop.exchange_id)
        with self.store.read() as conn:
            position_row = conn.execute(
                "SELECT body FROM shadow_positions WHERE account_key=? AND isin=? AND exchange_id=?",
                (self.account_key, *identity),
            ).fetchone()
        position = json.loads(position_row["body"]) if position_row else None
        if position is None or position["quantity"] < stop.qty:
            raise BrokerError("shadow stop exceeds the held quantity")
        intent = OrderIntent(
            intent_id=stop.client_order_id,
            client_order_id=stop.client_order_id,
            run_id="shadow-protection",
            ticker=stop.symbol,
            instrument_isin=stop.instrument_isin,
            exchange_id=stop.exchange_id,
            instrument_currency=position["currency"],
            trade_date=datetime.fromtimestamp(float(self._now()), ZoneInfo(self.session_timezone)).date().isoformat(),
            side=OrderSide.SELL,
            qty=stop.qty,
            order_type="limit",
            limit_price=stop.stop_price,
            reference_price=stop.stop_price,
            rating="protection",
            sizing_source="shadow_stop",
            mode="paper",
        )
        return self._create_order(intent, order_type="stop", stop_price=stop.stop_price)

    def submit_protected_entry(self, intent: OrderIntent, stop: StopSpec) -> BrokerOrder:
        raise BrokerError("shadow atomic protected entry is unsupported")

    def submit_protected_exit(
        self, intent: OrderIntent, stop: StopSpec, existing_stop_id: str,
    ) -> BrokerOrder:
        del stop, existing_stop_id
        raise BrokerError("shadow atomic protected exit is unsupported")

    def find_order(self, client_order_id: str) -> BrokerOrder | None:
        with self.store.read() as conn:
            row = self._load_order(conn, client_order_id)
        return self._order_from_row(row) if row is not None else None

    def list_orders(self, *, include_terminated: bool = False) -> list[BrokerOrder]:
        return [
            BrokerOrder.model_validate(row["order"])
            for row in self.list_order_records(include_terminated=include_terminated)
        ]

    def list_order_records(self, *, include_terminated: bool = False) -> list[dict[str, Any]]:
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT * FROM shadow_orders WHERE account_key=? ORDER BY rowid",
                (self.account_key,),
            ).fetchall()
        records = [json.loads(row["body"]) for row in rows]
        return records if include_terminated else [
            row for row in records if row["order"]["status"] in _ACTIVE
        ]

    def cancel(self, order_id: str) -> None:
        if not isinstance(order_id, str) or not order_id:
            raise BrokerError("shadow order id is invalid")
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM shadow_orders WHERE account_key=? AND order_id=?",
                (self.account_key, order_id),
            ).fetchone()
            if row is None:
                raise BrokerError("shadow order was not found")
            body = json.loads(row["body"])
            order = BrokerOrder.model_validate(body["order"])
            if order.status in TERMINAL_ORDER_STATUSES:
                return
            order.status = "canceled"
            order.canceled_at = float(self._now())
            body["order"] = order.model_dump(mode="json")
            conn.execute(
                "UPDATE shadow_orders SET state=?,body=? WHERE account_key=? AND client_order_id=?",
                (order.status, json.dumps(body, sort_keys=True, allow_nan=False),
                 self.account_key, order.client_order_id),
            )

    def _quote_age(self, quote: dict[str, Any]) -> float:
        return float(self._now()) - float(quote["observed_at"])

    def mark_stream_disconnected(self) -> None:
        self._live_quotes.clear()

    @staticmethod
    def _quote_identity(isin: str, exchange_id: str, currency: str) -> tuple[str, str, str]:
        if not isinstance(isin, str) or not isinstance(exchange_id, str) or not isinstance(currency, str):
            raise ValueError("shadow quote requires exact listing identity")
        return isin.strip().upper(), exchange_id.strip().upper(), currency.strip().upper()

    def on_quote(
        self,
        *,
        isin: str,
        exchange_id: str,
        currency: str,
        bid: float,
        ask: float,
        last: float | None,
        observed_at: datetime | str | float,
        market_open: bool | None = None,
    ) -> list[dict[str, Any]]:
        isin, exchange_id, currency = self._quote_identity(isin, exchange_id, currency)
        if (not valid_isin(isin) or not re.fullmatch(r"[A-Z0-9]{2,8}", exchange_id)
                or not re.fullmatch(r"[A-Z]{3}", currency)):
            raise ValueError("shadow quote listing identity is invalid")
        bid, ask = _positive(bid, "bid"), _positive(ask, "ask")
        last = _positive(last, "last") if last is not None else None
        observed_at = _epoch(observed_at)
        now = float(self._now())
        if ask < bid or observed_at > now + 30:
            raise ValueError("shadow quote is crossed or future-dated")
        quote = {
            "isin": isin,
            "exchange_id": exchange_id,
            "currency": currency,
            "bid": bid,
            "ask": ask,
            "last": last,
            "observed_at": observed_at,
        }
        if now - observed_at > self.quote_fresh_seconds:
            return []
        if market_open is None:
            market_open = self._clock(exchange_id).is_open
        if type(market_open) is not bool:
            raise ValueError("shadow market-open evidence is invalid")
        quote["market_open"] = market_open
        identity = (isin, exchange_id)
        self._live_quotes[identity] = quote
        encoded_quote = json.dumps(quote, sort_keys=True, separators=(",", ":"), allow_nan=False)
        quote_key = hashlib.sha256(encoded_quote.encode()).hexdigest()
        fills = []
        if currency != self.currency or not market_open:
            return fills

        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO shadow_quotes(account_key,isin,exchange_id,quote_key,observed_at,body) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,isin,exchange_id) DO UPDATE SET "
                "quote_key=excluded.quote_key,observed_at=excluded.observed_at,body=excluded.body",
                (self.account_key, isin, exchange_id, quote_key, observed_at, encoded_quote),
            )
            position_row = conn.execute(
                "SELECT body FROM shadow_positions WHERE account_key=? AND isin=? AND exchange_id=?",
                (self.account_key, isin, exchange_id),
            ).fetchone()
            held_quantity = (
                float(json.loads(position_row["body"])["quantity"])
                if position_row else 0.0
            )
            if position_row is not None:
                position = json.loads(position_row["body"])
                position.update(bid=bid, ask=ask, last=last, quote_at=observed_at)
                conn.execute(
                    "UPDATE shadow_positions SET body=? WHERE account_key=? AND isin=? AND exchange_id=?",
                    (json.dumps(position, sort_keys=True, allow_nan=False), self.account_key, isin, exchange_id),
                )
            orders = conn.execute(
                "SELECT * FROM shadow_orders WHERE account_key=? AND state IN "
                "('new','accepted','open','partially_filled') ORDER BY rowid",
                (self.account_key,),
            ).fetchall()
            account = conn.execute(
                "SELECT * FROM shadow_accounts WHERE account_key=?", (self.account_key,),
            ).fetchone()
            cash = float(account["cash"])
            for row in orders:
                body = json.loads(row["body"])
                request = body["request"]
                if (request["isin"], request["exchange_id"]) != identity:
                    continue
                order = BrokerOrder.model_validate(body["order"])
                try:
                    fill = self._eligible_fill(
                        order, request, body, quote, quote_key, cash, held_quantity,
                    )
                except BrokerError:
                    continue
                if fill is None:
                    continue
                fill_id = hashlib.sha256(
                    f"{self.account_key}\0{order.client_order_id}\0{quote_key}".encode(),
                ).hexdigest()
                prior = conn.execute(
                    "SELECT 1 FROM shadow_fills WHERE fill_id=?", (fill_id,),
                ).fetchone()
                if prior is not None:
                    continue
                qty, price, fee = fill
                amount = qty * price
                if order.side == OrderSide.BUY:
                    cash -= amount + fee
                    if cash < -1e-8:
                        continue
                else:
                    cash += amount - fee
                position_row = conn.execute(
                    "SELECT body FROM shadow_positions WHERE account_key=? AND isin=? AND exchange_id=?",
                    (self.account_key, isin, exchange_id),
                ).fetchone()
                position = json.loads(position_row["body"]) if position_row else {
                    "isin": isin,
                    "exchange_id": exchange_id,
                    "ticker": request["ticker"],
                    "currency": currency,
                    "quantity": 0.0,
                    "average_price": 0.0,
                    "bid": bid,
                    "ask": ask,
                    "last": last,
                    "quote_at": observed_at,
                }
                old_qty = float(position["quantity"])
                if order.side == OrderSide.BUY:
                    new_qty = old_qty + qty
                    position["average_price"] = (
                        old_qty * float(position["average_price"]) + qty * price
                    ) / new_qty
                else:
                    if qty > old_qty + 1e-8:
                        continue
                    new_qty = max(0.0, old_qty - qty)
                held_quantity = new_qty
                position["quantity"] = new_qty
                position.update(bid=bid, ask=ask, last=last, quote_at=observed_at)
                if new_qty <= 1e-8:
                    conn.execute(
                        "DELETE FROM shadow_positions WHERE account_key=? AND isin=? AND exchange_id=?",
                        (self.account_key, isin, exchange_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO shadow_positions(account_key,isin,exchange_id,body) VALUES(?,?,?,?) "
                        "ON CONFLICT(account_key,isin,exchange_id) DO UPDATE SET body=excluded.body",
                        (self.account_key, isin, exchange_id,
                         json.dumps(position, sort_keys=True, allow_nan=False)),
                    )
                prior_filled = order.filled_qty
                order.filled_qty = prior_filled + qty
                order.filled_avg_price = (
                    (float(order.filled_avg_price or 0) * prior_filled + price * qty)
                    / order.filled_qty
                )
                order.filled_at = observed_at
                order.status = "filled" if order.filled_qty >= float(order.qty or 0) - 1e-8 else "partially_filled"
                body["order"] = order.model_dump(mode="json")
                body["fees"] = float(body.get("fees", 0)) + fee
                fill_record = {
                    "fill_id": fill_id,
                    "environment": "shadow",
                    "account_key": self.account_key,
                    "listing": {"isin": isin, "exchange_id": exchange_id, "currency": currency},
                    "decision_id": request.get("decision_id"),
                    "intent_id": request.get("intent_id"),
                    "client_order_id": order.client_order_id,
                    "order_id": order.id,
                    "quantity": qty,
                    "price": price,
                    "fee": fee,
                    "quote_at": observed_at,
                    "spread": ask - bid,
                    "assumptions_version": self.assumptions_version,
                    "available_at": float(self._now()),
                }
                conn.execute(
                    "INSERT INTO shadow_fills(fill_id,account_key,client_order_id,order_id,quote_key,"
                    "isin,exchange_id,quantity,price,fee,quote_at,spread,assumptions_version,available_at,body) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fill_id, self.account_key, order.client_order_id, order.id, quote_key,
                     isin, exchange_id, qty, price, fee, observed_at, ask - bid,
                     self.assumptions_version, float(self._now()),
                     json.dumps(fill_record, sort_keys=True, allow_nan=False)),
                )
                conn.execute(
                    "UPDATE shadow_orders SET state=?,body=? WHERE account_key=? AND client_order_id=?",
                    (order.status, json.dumps(body, sort_keys=True, allow_nan=False),
                     self.account_key, order.client_order_id),
                )
                fills.append(fill_record)
            conn.execute(
                "UPDATE shadow_accounts SET cash=?,updated_at=? WHERE account_key=?",
                (cash, float(self._now()), self.account_key),
            )
        return fills

    def _eligible_fill(self, order, request, body, quote, quote_key, cash, held_quantity):
        del quote_key
        remaining = float(order.qty or 0) - float(order.filled_qty)
        if remaining <= 1e-8:
            return None
        side = order.side
        if side not in {OrderSide.BUY, OrderSide.SELL}:
            return None
        slip = self.slippage_bps / 10_000
        if request["order_type"] == "market":
            price = quote["ask"] * (1 + slip) if side == OrderSide.BUY else quote["bid"] * (1 - slip)
        elif request["order_type"] == "limit":
            price = quote["ask"] * (1 + slip) if side == OrderSide.BUY else quote["bid"] * (1 - slip)
            limit = float(request["limit_price"])
            if (side == OrderSide.BUY and price > limit) or (side == OrderSide.SELL and price < limit):
                return None
        elif request["order_type"] == "stop":
            if side != OrderSide.SELL or quote["bid"] > float(request["stop_price"]):
                return None
            price = quote["bid"] * (1 - slip)
        else:
            return None
        if not math.isfinite(price) or price <= 0:
            return None
        digest = hashlib.sha256(
            f"{self.scenario_seed}\0{order.id}\0{quote['observed_at']}\0{quote['bid']}\0{quote['ask']}".encode(),
        ).digest()
        outcome = int.from_bytes(digest[:8], "big") / (2**64)
        qty = remaining
        if self.partial_fill_probability and outcome < self.partial_fill_probability:
            qty = max(min(remaining, 1e-8), remaining * self.partial_fill_fraction)
        if side == OrderSide.SELL:
            qty = min(qty, held_quantity)
            if qty <= 1e-8:
                return None
        if (side == OrderSide.BUY
                and price * qty + (self.fee_per_order if order.filled_qty <= 1e-8 else 0)
                > cash + 1e-8):
            return None
        fee = self.fee_per_order if order.filled_qty <= 1e-8 else 0.0
        return qty, price, fee

    def snapshot(self) -> BrokerSnapshot:
        with self.store.read() as conn:
            account = conn.execute(
                "SELECT * FROM shadow_accounts WHERE account_key=?", (self.account_key,),
            ).fetchone()
            positions = [json.loads(row["body"]) for row in conn.execute(
                "SELECT body FROM shadow_positions WHERE account_key=? ORDER BY isin,exchange_id",
                (self.account_key,),
            ).fetchall()]
            orders = [json.loads(row["body"]) for row in conn.execute(
                "SELECT body FROM shadow_orders WHERE account_key=? ORDER BY rowid",
                (self.account_key,),
            ).fetchall()]
        active_orders = [item for item in orders if item["order"]["status"] in _ACTIVE]
        required_listings = {
            (item["isin"], item["exchange_id"]): item["currency"] for item in positions
        }
        required_listings.update({
            (item["request"]["isin"], item["request"]["exchange_id"]): item["request"]["currency"]
            for item in active_orders
        })
        fresh = all(
            currency == self.currency
            and (quote := self._live_quotes.get(identity)) is not None
            and quote.get("market_open") is True
            and self._quote_age(quote) <= self.quote_fresh_seconds
            for identity, currency in required_listings.items()
        )
        keys: dict[str, set[tuple[str, str]]] = {}
        for item in positions:
            keys.setdefault(item["ticker"], set()).add((item["isin"], item["exchange_id"]))
        for item in active_orders:
            request = item["request"]
            keys.setdefault(request["ticker"], set()).add(
                (request["isin"], request["exchange_id"]),
            )
        symbols = {
            (item["isin"], item["exchange_id"]): (
                f"{item['isin']}@{item['exchange_id']}"
                if len(keys[item["ticker"]]) > 1 else item["ticker"]
            )
            for item in positions
        }
        quantities = {symbols[(p["isin"], p["exchange_id"])]: p["quantity"] for p in positions}
        instruments = {
            symbols[(p["isin"], p["exchange_id"])]: {
                "ticker": p["ticker"], "isin": p["isin"],
                "exchange_id": p["exchange_id"], "currency": p["currency"],
                "data_symbol": p["ticker"],
            }
            for p in positions
        }
        now = float(self._now())
        values = None
        day_pl = float("nan")
        if fresh:
            values = {
                symbols[(p["isin"], p["exchange_id"])]: p["quantity"] * p["bid"]
                for p in positions
            }
            equity = float(account["cash"]) + sum(values.values())
            local_date = datetime.fromtimestamp(now, ZoneInfo(self.session_timezone)).date().isoformat()
            with self.store.connect() as conn:
                conn.execute(
                    "UPDATE shadow_accounts SET day_date=?,day_start_equity=? "
                    "WHERE account_key=? AND (day_date IS NULL OR day_date<>?)",
                    (local_date, equity, self.account_key, local_date),
                )
                account = conn.execute(
                    "SELECT * FROM shadow_accounts WHERE account_key=?", (self.account_key,),
                ).fetchone()
            start_equity = account["day_start_equity"]
            if isinstance(start_equity, (int, float)) and math.isfinite(start_equity):
                day_pl = equity - float(start_equity)
        else:
            equity = float("nan")
        exchanges = {
            item["exchange_id"] for item in positions
        } | {
            item["request"]["exchange_id"] for item in active_orders
        }
        if not exchanges:
            exchanges = {"LSX"}
        try:
            market_open = all(self._clock(exchange).is_open for exchange in exchanges)
        except Exception:
            market_open = False
        identity_keys = {
            identity: f"{identity[0]}@{identity[1]}" if len(keys[item_ticker]) > 1 else item_ticker
            for identity, item_ticker in (
                ((item["request"]["isin"], item["request"]["exchange_id"]), item["request"]["ticker"])
                for item in active_orders
            )
        }
        open_orders = []
        for item in active_orders:
            order = BrokerOrder.model_validate(item["order"])
            identity = (item["request"]["isin"], item["request"]["exchange_id"])
            if identity in identity_keys:
                order.symbol = identity_keys[identity]
            open_orders.append(order)
        return BrokerSnapshot(
            cash=float(account["cash"]),
            equity=equity,
            day_pl=day_pl,
            positions=quantities,
            position_values=values,
            open_orders=open_orders,
            market_open=market_open and fresh,
            account_mode="paper",
            currency=self.currency,
            account_key=self.account_key,
            session_timezone=self.session_timezone,
            position_avg_prices={
                symbols[(p["isin"], p["exchange_id"])]: p["average_price"] for p in positions
            },
            instrument_currencies={
                symbols[(p["isin"], p["exchange_id"])]: p["currency"] for p in positions
            },
            position_instruments=instruments,
            observed_at=now,
        )

    def list_verified_fills(self, *, since: float = 0) -> list[dict[str, Any]]:
        if isinstance(since, bool) or not isinstance(since, (int, float)) or not math.isfinite(since) or since < 0:
            raise ValueError("shadow ledger cutoff is invalid")
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT body FROM shadow_fills WHERE account_key=? AND available_at>=? "
                "ORDER BY available_at,fill_id",
                (self.account_key, float(since)),
            ).fetchall()
        return [json.loads(row["body"]) for row in rows]


class PersistentShadowQuoteStream:
    """Reconnect one ticker-only websocket; never request live account or orders."""

    def __init__(
        self,
        client_factory,
        broker: ShadowTradeRepublicBroker,
        listings,
        *,
        reconnect_min_seconds: float = 0.5,
        reconnect_max_seconds: float = 30,
    ):
        from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity

        if reconnect_min_seconds <= 0 or reconnect_max_seconds < reconnect_min_seconds:
            raise ValueError("shadow stream reconnect bounds are invalid")
        if not isinstance(listings, (list, tuple)) or not listings or len(listings) > 50:
            raise ValueError("shadow stream needs a bounded listing universe")
        normalized = []
        seen = set()
        for item in listings:
            identity = InstrumentIdentity.model_validate(item)
            if not identity.currency:
                raise ValueError("shadow stream listing currency is required")
            key = identity.isin, identity.exchange_id
            if key in seen:
                raise ValueError("shadow stream listing universe contains duplicates")
            seen.add(key)
            normalized.append(identity)
        self.client_factory = client_factory
        self.broker = broker
        self.listings = normalized
        self.reconnect_min_seconds = float(reconnect_min_seconds)
        self.reconnect_max_seconds = float(reconnect_max_seconds)
        self._task: asyncio.Task | None = None
        self._client = None
        self._closed = False
        self._startup = asyncio.Event()
        self._quote_changed = asyncio.Event()
        self.connected = False
        self._consumers: set[asyncio.Task] = set()

    async def start(self) -> None:
        if self._closed:
            raise BrokerError("shadow quote stream is closed")
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._startup.wait(), timeout=10)
        except asyncio.TimeoutError:
            raise BrokerError("shadow quote stream is disconnected") from None

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
        self._client = None
        self.connected = False
        self._startup.clear()
        self.broker.mark_stream_disconnected()

    async def wait_for_quotes(self, timeout_seconds: float = 10) -> None:
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("shadow quote wait must be finite and positive")
        deadline = asyncio.get_running_loop().time() + float(timeout_seconds)
        required = {(item.isin, item.exchange_id) for item in self.listings}
        while True:
            if required <= set(self.broker._live_quotes) and all(
                self.broker._live_quotes[key].get("market_open") is not None
                and self.broker._quote_age(self.broker._live_quotes[key])
                <= self.broker.quote_fresh_seconds
                for key in required
            ):
                return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise BrokerError("shadow quote stream did not provide a fresh baseline")
            self._quote_changed.clear()
            try:
                await asyncio.wait_for(self._quote_changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                raise BrokerError("shadow quote stream did not provide a fresh baseline") from None

    async def _run(self) -> None:
        import random

        delay = self.reconnect_min_seconds
        while not self._closed:
            client = None
            try:
                client = self.client_factory()
                self._client = client
                session = getattr(client, "session", None)
                if session is None or not session.has_session:
                    raise BrokerError("Trade Republic session is unavailable for shadow quotes")
                await client.ws.connect()
                self._consumers.clear()
                for identity in self.listings:
                    subscription = await client.ws.subscribe({
                        "type": "ticker", "id": f"{identity.isin}.{identity.exchange_id}",
                    })
                    task = asyncio.create_task(self._consume(client, identity, subscription))
                    self._consumers.add(task)
                    task.add_done_callback(self._consumers.discard)
                reader = getattr(client.ws, "_reader", None)
                if reader is None:
                    raise BrokerError("shadow quote websocket reader is unavailable")
                self.connected = True
                self._startup.set()
                delay = self.reconnect_min_seconds
                await reader
                if not self._closed:
                    raise ConnectionError("shadow quote stream ended")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected = False
                self._startup.clear()
                self.broker.mark_stream_disconnected()
            finally:
                self.connected = False
                self.broker.mark_stream_disconnected()
                tasks = tuple(self._consumers)
                self._consumers.clear()
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.aclose()
                if self._client is client:
                    self._client = None
            if not self._closed:
                await asyncio.sleep(delay * random.uniform(0.8, 1.2))
                delay = min(delay * 2, self.reconnect_max_seconds)

    async def _consume(self, client, identity, subscription) -> None:
        from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider

        class TickerFrame:
            def __init__(self, value):
                self.value = value

            async def ticker(self, isin, exchange_id=None):
                del isin, exchange_id
                return self.value

        try:
            while True:
                value = await subscription.get()
                frame_provider = TradeRepublicProvider(
                    TickerFrame(value), max_quote_age_seconds=30,
                )
                quote = await frame_provider.quote_for_identity(identity)
                market_clock = self.broker._clock(identity.exchange_id)
                self.broker.on_quote(
                    isin=identity.isin,
                    exchange_id=identity.exchange_id,
                    currency=identity.currency,
                    bid=float(quote.bid),
                    ask=float(quote.ask),
                    last=float(quote.last) if quote.last is not None else None,
                    observed_at=quote.observed_at,
                    market_open=market_clock.is_open,
                )
                self._quote_changed.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await client.ws.close()
