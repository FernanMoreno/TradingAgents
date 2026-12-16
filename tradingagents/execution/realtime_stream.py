"""Bounded process-local market cache and closed-set trigger evaluator."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from tradingagents.mcp_errors import McpServiceError
from tradingagents.traderepublic_triggers import normalize_trigger_conditions


def _instant(value: datetime | str | float | int) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = datetime.fromtimestamp(float(value), timezone.utc)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("stream timestamp is invalid")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("stream timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _finite_price(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be finite and positive")
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return price


@dataclass(frozen=True)
class _QuoteEntry:
    value: dict[str, Any]
    observed_at: datetime
    received_monotonic: float
    generation: int


class RealtimeStreamCache:
    """One-account cache. Reads never mutate durable execution or risk state."""

    def __init__(
        self,
        *,
        account_scope: str,
        quote_fresh_seconds: float = 15,
        account_fresh_seconds: float = 5,
        order_fresh_seconds: float = 5,
        max_listings: int = 50,
        max_wait_seconds: float = 20,
        now=time.time,
        monotonic=time.monotonic,
    ):
        if not account_scope or len(account_scope) > 160:
            raise ValueError("stream account scope is invalid")
        for value, label in (
            (quote_fresh_seconds, "quote freshness"),
            (account_fresh_seconds, "account freshness"),
            (order_fresh_seconds, "order freshness"),
            (max_wait_seconds, "wait cap"),
        ):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{label} must be finite and positive")
        if type(max_listings) is not int or not 1 <= max_listings <= 500:
            raise ValueError("maximum listing count must be between 1 and 500")
        self.account_scope = account_scope
        self.quote_fresh_seconds = quote_fresh_seconds
        self.account_fresh_seconds = account_fresh_seconds
        self.order_fresh_seconds = order_fresh_seconds
        self.max_listings = max_listings
        self.max_wait_seconds = max_wait_seconds
        self._now = now
        self._monotonic = monotonic
        self._condition = asyncio.Condition()
        self._quotes: dict[tuple[str, str], _QuoteEntry] = {}
        self._account: tuple[Any, datetime, float] | None = None
        self._orders: tuple[list[dict[str, Any]], datetime, float] | None = None
        self._order_states: dict[str, tuple[str, datetime]] = {}
        self._markets: dict[str, tuple[bool, datetime]] = {}
        self._review_events: dict[str, dict[str, Any]] = {}
        self._review_events_available = False
        self._connected = False
        self._generation = 0
        self._last_frame_at: datetime | None = None
        self._last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    async def begin_generation(self) -> int:
        async with self._condition:
            self._generation += 1
            self._connected = False
            self._last_error = None
            self._quotes.clear()
            self._account = None
            self._orders = None
            self._order_states.clear()
            self._markets.clear()
            self._condition.notify_all()
            return self._generation

    async def set_connected(self, connected: bool, *, error_code: str | None = None) -> None:
        async with self._condition:
            self._connected = bool(connected)
            self._last_error = error_code if not connected else None
            if not connected:
                # Cached values remain visible for diagnosis, but are never fresh.
                self._quotes.clear()
            self._condition.notify_all()

    async def publish_quote(
        self,
        *,
        isin: str,
        exchange_id: str,
        currency: str,
        bid: float,
        ask: float,
        last: float | None,
        observed_at: datetime | str | float | int,
        generation: int | None = None,
    ) -> None:
        isin = isin.strip().upper() if isinstance(isin, str) else ""
        exchange_id = exchange_id.strip().upper() if isinstance(exchange_id, str) else ""
        currency = currency.strip().upper() if isinstance(currency, str) else ""
        if len(isin) != 12 or not exchange_id or len(exchange_id) > 8:
            raise ValueError("quote listing identity is invalid")
        if len(currency) != 3 or not currency.isalpha():
            raise ValueError("quote currency is invalid")
        bid, ask = _finite_price(bid, "bid"), _finite_price(ask, "ask")
        if ask < bid:
            raise ValueError("executable quote is crossed")
        last_price = _finite_price(last, "last") if last is not None else None
        stamp = _instant(observed_at)
        if stamp.timestamp() > self._now() + 30:
            raise ValueError("quote timestamp is future-dated")
        received = self._monotonic()
        async with self._condition:
            active_generation = self._generation
            if generation is not None and generation != active_generation:
                return
            key = (isin, exchange_id)
            if key not in self._quotes and len(self._quotes) >= self.max_listings:
                raise McpServiceError("resource_contention")
            value = {
                "isin": isin,
                "exchange_id": exchange_id,
                "currency": currency,
                "bid": bid,
                "ask": ask,
                "last": last_price,
                "observed_at": stamp.isoformat(),
            }
            self._quotes[key] = _QuoteEntry(value, stamp, received, active_generation)
            self._last_frame_at = _instant(self._now())
            self._connected = True
            self._condition.notify_all()

    async def publish_account(
        self, value: Any, *, observed_at: datetime | str | float | int,
        generation: int | None = None,
    ) -> None:
        stamp = _instant(observed_at)
        async with self._condition:
            if generation is not None and generation != self._generation:
                return
            self._account = (value, stamp, self._monotonic())
            self._last_frame_at = _instant(self._now())
            self._connected = True
            self._condition.notify_all()

    async def publish_orders(
        self, orders: list[dict[str, Any]], *, observed_at: datetime | str | float | int,
        generation: int | None = None,
    ) -> None:
        if not isinstance(orders, list) or any(not isinstance(item, dict) for item in orders):
            raise ValueError("stream orders are malformed")
        stamp = _instant(observed_at)
        states: dict[str, tuple[str, datetime]] = {}
        for order in orders:
            order_id = order.get("id") or order.get("order_id")
            status = order.get("status")
            if isinstance(order_id, str) and order_id and isinstance(status, str) and status:
                states[order_id] = (status.lower(), stamp)
        async with self._condition:
            if generation is not None and generation != self._generation:
                return
            self._orders = (list(orders), stamp, self._monotonic())
            self._order_states.update(states)
            self._last_frame_at = _instant(self._now())
            self._connected = True
            self._condition.notify_all()

    async def publish_market_state(
        self, exchange_id: str, is_open: bool, *, observed_at: datetime | str | float | int,
        generation: int | None = None,
    ) -> None:
        if not isinstance(exchange_id, str) or not exchange_id.strip() or type(is_open) is not bool:
            raise ValueError("market state is invalid")
        stamp = _instant(observed_at)
        async with self._condition:
            if generation is not None and generation != self._generation:
                return
            self._markets[exchange_id.strip().upper()] = (is_open, stamp)
            self._last_frame_at = _instant(self._now())
            self._condition.notify_all()

    async def publish_review_pending(self, event: dict[str, Any]) -> None:
        required = {"event_id", "account_scope", "reason", "observed_at", "expires_at"}
        if not isinstance(event, dict) or not required.issubset(event):
            raise ValueError("review event is malformed")
        allowed = required | {"isin", "exchange_id"}
        if set(event) - allowed:
            raise ValueError("review event has unsupported fields")
        if event["account_scope"] != self.account_scope:
            raise McpServiceError("policy_refusal")
        event_id = event["event_id"]
        if not isinstance(event_id, str) or not event_id or len(event_id) > 160:
            raise ValueError("review event id is invalid")
        if not isinstance(event["reason"], str) or not event["reason"].strip() or len(event["reason"]) > 500:
            raise ValueError("review event reason is invalid")
        if ("isin" in event or "exchange_id" in event) and not {
            "isin", "exchange_id",
        }.issubset(event):
            raise ValueError("review event listing identity is incomplete")
        if "isin" in event:
            from tradingagents.execution.broker.traderepublic.models import valid_isin

            if (not isinstance(event["isin"], str) or not valid_isin(event["isin"].upper())
                    or not isinstance(event["exchange_id"], str)
                    or not event["exchange_id"].strip() or len(event["exchange_id"]) > 8):
                raise ValueError("review event listing identity is invalid")
        normalized = dict(event)
        normalized["observed_at"] = _instant(event["observed_at"]).isoformat()
        normalized["expires_at"] = _instant(event["expires_at"]).isoformat()
        if _instant(normalized["expires_at"]) <= _instant(normalized["observed_at"]):
            raise ValueError("review event expiry must follow observation")
        async with self._condition:
            self._review_events[event_id] = normalized
            self._review_events_available = True
            if len(self._review_events) > 1000:
                oldest = min(
                    self._review_events,
                    key=lambda key: self._review_events[key]["observed_at"],
                )
                self._review_events.pop(oldest, None)
            self._condition.notify_all()

    async def synchronize_review_events(self, events: list[dict[str, Any]]) -> None:
        """Replace the durable-event view without claiming or consuming events."""
        if not isinstance(events, list) or len(events) > 1000:
            raise ValueError("review event snapshot is invalid")
        identifiers = [
            event.get("event_id") if isinstance(event, dict) else None for event in events
        ]
        if (any(not isinstance(item, str) or not item for item in identifiers)
                or len(set(identifiers)) != len(identifiers)):
            raise ValueError("review event snapshot contains invalid identities")
        for event in events:
            await self.publish_review_pending(event)
        async with self._condition:
            retained = set(identifiers)
            self._review_events = {
                key: value for key, value in self._review_events.items() if key in retained
            }
            self._review_events_available = True
            self._condition.notify_all()

    async def remove_review_events(self, event_ids: list[str]) -> None:
        """Remove acknowledged or expired IDs from this process-local cache."""
        if (not isinstance(event_ids, list)
                or any(not isinstance(item, str) or not item for item in event_ids)):
            raise ValueError("review event identities are invalid")
        async with self._condition:
            for event_id in event_ids:
                self._review_events.pop(event_id, None)
            self._condition.notify_all()

    async def review_event_source_available(self) -> None:
        async with self._condition:
            self._review_events_available = True
            self._condition.notify_all()

    def _fresh(self, received: float, budget: float) -> bool:
        return self._connected and self._monotonic() - received <= budget

    async def market_snapshot(
        self, listings: list[dict[str, str]] | None = None
    ) -> dict[str, Any]:
        if listings is not None and not isinstance(listings, list):
            raise ValueError("listings must be a list")
        if listings is not None and len(listings) > self.max_listings:
            raise ValueError("listing count exceeds the stream limit")
        requested: set[tuple[str, str]] | None = None
        if listings is not None:
            requested = set()
            for listing in listings:
                if not isinstance(listing, dict):
                    raise ValueError("listing identity must include ISIN and exchange id")
                isin, exchange = listing.get("isin"), listing.get("exchange_id")
                if not isinstance(isin, str) or not isinstance(exchange, str):
                    raise ValueError("listing identity must include ISIN and exchange id")
                requested.add((isin.upper(), exchange.upper()))
        async with self._condition:
            quote_rows = []
            for key, entry in sorted(self._quotes.items()):
                if requested is not None and key not in requested:
                    continue
                row = dict(entry.value)
                row["fresh"] = self._fresh(entry.received_monotonic, self.quote_fresh_seconds)
                quote_rows.append(row)
            account = None
            if self._account is not None:
                value, stamp, received = self._account
                account = {
                    "value": value,
                    "observed_at": stamp.isoformat(),
                    "fresh": self._fresh(received, self.account_fresh_seconds),
                }
            orders = None
            if self._orders is not None:
                value, stamp, received = self._orders
                orders = {
                    "value": list(value),
                    "observed_at": stamp.isoformat(),
                    "fresh": self._fresh(received, self.order_fresh_seconds),
                }
            return {
                "source": "trade_republic_stream_cache",
                "account_scope": self.account_scope,
                "quotes": quote_rows,
                "account": account,
                "orders": orders,
                "stream": {
                    "connected": self._connected,
                    "generation": self._generation,
                    "last_frame_at": self._last_frame_at.isoformat() if self._last_frame_at else None,
                    "error_code": self._last_error,
                },
            }

    @staticmethod
    def _normalize_conditions(conditions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return normalize_trigger_conditions(conditions)

    async def _matched(self, condition: dict[str, Any]) -> dict[str, Any] | None:
        kind = condition["kind"]
        now_utc = _instant(self._now())
        if kind in {"price_above", "price_below", "bid_below_stop_buffer", "quote_stale"}:
            entry = self._quotes.get((condition["isin"], condition["exchange_id"]))
            if kind == "quote_stale":
                if entry is None or not self._fresh(entry.received_monotonic, self.quote_fresh_seconds):
                    return {
                        "kind": kind, "isin": condition["isin"],
                        "exchange_id": condition["exchange_id"],
                        "observed_at": now_utc.isoformat(), "reason": "quote_stale",
                    }
                return None
            if not self._connected or entry is None or not self._fresh(
                entry.received_monotonic, self.quote_fresh_seconds
            ):
                return None
            value = entry.value
            observed = (
                kind == "price_above" and value["ask"] >= condition["price"]
                or kind == "price_below" and value["last"] is not None
                and value["last"] <= condition["price"]
                or kind == "bid_below_stop_buffer" and value["bid"] <= condition["price"]
            )
            if observed:
                return {
                    "kind": kind, "isin": condition["isin"],
                    "exchange_id": condition["exchange_id"],
                    "price": value["ask"] if kind == "price_above" else value["bid"],
                    "observed_at": value["observed_at"],
                }
            return None
        if kind == "order_terminal":
            state = self._order_states.get(condition["order_id"])
            if state is not None and state[0] in {
                "filled", "canceled", "cancelled", "expired", "rejected", "closed",
            }:
                return {
                    "kind": kind, "order_id": condition["order_id"],
                    "status": state[0], "observed_at": state[1].isoformat(),
                }
            return None
        if kind == "market_open":
            state = self._markets.get(condition["exchange_id"])
            if state is not None and state[0] and self._connected:
                return {
                    "kind": kind, "exchange_id": condition["exchange_id"],
                    "observed_at": state[1].isoformat(),
                }
            return None
        if kind == "review_pending":
            for event_id, event in self._review_events.items():
                if condition.get("event_id") not in {None, event_id}:
                    continue
                if _instant(event["expires_at"]) > now_utc:
                    return {"kind": kind, **event}
            return None
        return None

    async def wait_for_trigger(
        self, conditions: list[dict[str, Any]], timeout_seconds: float
    ) -> dict[str, Any]:
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
                or timeout_seconds > self.max_wait_seconds):
            raise ValueError("timeout_seconds exceeds the configured server cap")
        normalized = self._normalize_conditions(conditions)
        if (any(item["kind"] == "review_pending" for item in normalized)
                and not self._review_events_available):
            raise McpServiceError("unavailable_input")
        deadline = self._monotonic() + float(timeout_seconds)
        while True:
            async with self._condition:
                if not self._connected:
                    raise McpServiceError("disconnected")
                for condition in normalized:
                    matched = await self._matched(condition)
                    if matched is not None:
                        return {"status": "triggered", "trigger_id": uuid4().hex, **matched}
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    return {"status": "timeout", "observed_at": _instant(self._now()).isoformat()}
                until_stale = [
                    max(0.001, self.quote_fresh_seconds - (
                        self._monotonic() - self._quotes[(item["isin"], item["exchange_id"])].received_monotonic
                    ))
                    for item in normalized
                    if item["kind"] == "quote_stale"
                    and (item["isin"], item["exchange_id"]) in self._quotes
                    and self._fresh(
                        self._quotes[(item["isin"], item["exchange_id"])].received_monotonic,
                        self.quote_fresh_seconds,
                    )
                ]
                wake_after = min([remaining, *until_stale])
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=wake_after)
                except asyncio.TimeoutError:
                    if self._monotonic() >= deadline:
                        return {"status": "timeout", "observed_at": _instant(self._now()).isoformat()}
                    continue


class _CachedSnapshotClient:
    def __init__(self, owner):
        self.owner = owner

    async def cash(self):
        return self.owner._parts["cash"]

    async def available_cash(self):
        return self.owner._parts["availableCash"]

    async def portfolio(self):
        return self.owner._parts["portfolio"]

    async def orders(self, terminated: bool = False):
        del terminated
        return self.owner._parts["orders"]

    async def account(self):
        return self.owner._account

    async def instrument(self, isin: str):
        return await self.owner._client.instrument(isin)


class _TickerFrameClient:
    def __init__(self, payload: dict[str, Any]):
        self.payload = payload

    async def ticker(self, isin: str, exchange_id: str | None = None):
        del isin, exchange_id
        return self.payload


class PersistentTradeRepublicStream:
    """One reconnecting websocket owner for one server process and account."""

    def __init__(
        self,
        client_factory,
        *,
        account_scope: str,
        cache: RealtimeStreamCache | None = None,
        market_data_only: bool = False,
        on_quote=None,
        reconnect_min_seconds: float = 0.5,
        reconnect_max_seconds: float = 30,
    ):
        if reconnect_min_seconds <= 0 or reconnect_max_seconds < reconnect_min_seconds:
            raise ValueError("stream reconnect bounds are invalid")
        self.client_factory = client_factory
        self.cache = cache or RealtimeStreamCache(account_scope=account_scope)
        self.market_data_only = bool(market_data_only)
        self.on_quote = on_quote
        self._market_clocks: dict[str, tuple[bool, float]] = {}
        self._market_clock_lock = asyncio.Lock()
        self.reconnect_min_seconds = reconnect_min_seconds
        self.reconnect_max_seconds = reconnect_max_seconds
        self._maintenance: asyncio.Task | None = None
        self._startup = asyncio.Event()
        self._closed = False
        self._client = None
        self._account: dict[str, Any] | None = None
        self._parts: dict[str, Any] = {}
        self._desired: dict[tuple[str, str], Any] = {}
        self._active_keys: set[tuple[str, str]] = set()
        self._generation = 0
        self._subscribers: set[asyncio.Task] = set()

    async def start(self) -> None:
        if self._closed:
            raise McpServiceError("disconnected")
        if self._maintenance is None or self._maintenance.done():
            self._maintenance = asyncio.create_task(self._maintain())
        try:
            await asyncio.wait_for(self._startup.wait(), timeout=10)
        except asyncio.TimeoutError:
            raise McpServiceError("disconnected") from None

    async def close(self) -> None:
        self._closed = True
        task = self._maintenance
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
        self._client = None
        await self.cache.set_connected(False, error_code="disconnected")

    async def _maintain(self) -> None:
        import random

        delay = self.reconnect_min_seconds
        while not self._closed:
            client = None
            try:
                client = self.client_factory()
                self._client = client
                session = getattr(client, "session", None)
                if session is not None and not session.has_session:
                    raise ConnectionError("session_missing")
                sec_account = None
                if not self.market_data_only:
                    self._account = await client.account()
                    sec_account = self._account.get("securitiesAccountNumber")
                    if not sec_account:
                        raise ValueError("securities account is unavailable")
                    self.cache.account_scope = hashlib.sha256(
                        str(sec_account).encode("utf-8")
                    ).hexdigest()[:32]
                await client.ws.connect()
                self._generation = await self.cache.begin_generation()
                await self.cache.set_connected(True)
                self._parts = {}
                if not self.market_data_only:
                    payloads = {
                        "cash": {"type": "cash"},
                        "availableCash": {"type": "availableCash"},
                        "portfolio": {
                            "type": "compactPortfolioByType", "secAccNo": str(sec_account),
                        },
                        "orders": {"type": "orders"},
                    }
                    for channel, payload in payloads.items():
                        self._spawn_consumer(
                            client, channel, await client.ws.subscribe(payload),
                            generation=self._generation,
                        )
                self._active_keys.clear()
                for identity in tuple(self._desired.values()):
                    await self._subscribe_ticker(client, identity)
                self._startup.set()
                delay = self.reconnect_min_seconds
                reader = getattr(client.ws, "_reader", None)
                if reader is None:
                    raise ConnectionError("websocket reader is unavailable")
                await reader
                if not self._closed:
                    raise ConnectionError("websocket ended")
            except asyncio.CancelledError:
                raise
            except Exception:
                self._startup.clear()
                await self.cache.set_connected(False, error_code="disconnected")
            finally:
                tasks = tuple(self._subscribers)
                self._subscribers.clear()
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

    def _spawn_consumer(self, client, channel: str, subscription, identity=None,
                        generation: int | None = None) -> None:
        captured_generation = self._generation if generation is None else generation
        task = asyncio.create_task(
            self._consume(client, channel, subscription, identity, captured_generation)
        )
        self._subscribers.add(task)
        task.add_done_callback(self._subscribers.discard)

    async def _consume(self, client, channel: str, subscription, identity=None,
                       generation: int | None = None) -> None:
        from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider

        try:
            while True:
                value = await subscription.get()
                if generation is not None and generation != self._generation:
                    return
                observed_at = _instant(time.time())
                if channel == "ticker":
                    quote = await TradeRepublicProvider(
                        _TickerFrameClient(value), max_quote_age_seconds=30,
                    ).quote_for_identity(identity)
                    await self.cache.publish_quote(
                        isin=identity.isin,
                        exchange_id=identity.exchange_id,
                        currency=identity.currency,
                        bid=float(quote.bid),
                        ask=float(quote.ask),
                        last=float(quote.last) if quote.last is not None else None,
                        observed_at=quote.observed_at,
                        generation=generation,
                    )
                    if self.on_quote is not None:
                        market_open = await self._market_open(client, identity.exchange_id)
                        update = {
                            "isin": identity.isin,
                            "exchange_id": identity.exchange_id,
                            "currency": identity.currency,
                            "bid": float(quote.bid),
                            "ask": float(quote.ask),
                            "last": float(quote.last) if quote.last is not None else None,
                            "observed_at": quote.observed_at,
                            "market_open": market_open,
                        }
                        callback_result = self.on_quote(update)
                        if asyncio.iscoroutine(callback_result):
                            await callback_result
                else:
                    self._parts[channel] = value
                    if channel == "orders":
                        provider = TradeRepublicProvider(_CachedSnapshotClient(self))
                        rows = await provider.orders_snapshot()
                        normalized_orders = [row.model_dump(mode="json") for row in rows]
                        await self.cache.publish_orders(
                            normalized_orders, observed_at=observed_at,
                            generation=generation,
                        )
                    if {"cash", "availableCash", "portfolio", "orders"}.issubset(self._parts):
                        snapshot_client = _CachedSnapshotClient(self)
                        snapshot = await TradeRepublicProvider(snapshot_client).account_snapshot()
                        await self.cache.publish_account(
                            snapshot.model_dump(mode="json"), observed_at=observed_at,
                            generation=generation,
                        )
                        normalized_orders = [row.model_dump(mode="json") for row in snapshot.orders]
                        await self.cache.publish_orders(
                            normalized_orders, observed_at=observed_at,
                            generation=generation,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Invalid subscription state invalidates the connection. The owner
            # reconnects and requires new baselines before publishing data.
            with contextlib.suppress(Exception):
                await client.ws.close()

    async def _market_open(self, client, exchange_id: str) -> bool:
        now = time.monotonic()
        async with self._market_clock_lock:
            cached = self._market_clocks.get(exchange_id)
            if cached is not None and now - cached[1] < 30:
                return cached[0]
            from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider

            result = await TradeRepublicProvider(client).market_clock(exchange_id)
            is_open = result.get("is_open")
            if type(is_open) is not bool:
                raise ValueError("exchange market clock is malformed")
            self._market_clocks[exchange_id] = (is_open, now)
            return is_open

    async def _subscribe_ticker(self, client, identity) -> None:
        key = (identity.isin, identity.exchange_id)
        if key in self._active_keys:
            return
        if len(self._active_keys) >= self.cache.max_listings:
            raise McpServiceError("resource_contention")
        subscription = await client.ws.subscribe({
            "type": "ticker", "id": f"{identity.isin}.{identity.exchange_id}",
        })
        self._active_keys.add(key)
        self._spawn_consumer(
            client, "ticker", subscription, identity, self._generation,
        )

    async def market_snapshot(self, listings: list[dict[str, str]] | None = None) -> dict[str, Any]:
        await self.start()
        if listings is not None:
            if not isinstance(listings, list) or len(listings) > self.cache.max_listings:
                raise ValueError("listing count exceeds the stream limit")
            for listing in listings:
                if not isinstance(listing, dict):
                    raise ValueError("listing identity must include ISIN and exchange id")
                isin, exchange = listing.get("isin"), listing.get("exchange_id")
                if not isinstance(isin, str) or not isinstance(exchange, str):
                    raise ValueError("listing identity must include ISIN and exchange id")
                key = (isin.upper(), exchange.upper())
                identity = self._desired.get(key)
                if identity is None:
                    from tradingagents.execution.broker.traderepublic.provider import (
                        TradeRepublicProvider,
                    )

                    identity = await TradeRepublicProvider(self._client).instrument(*key)
                    if (identity.isin, identity.exchange_id) != key:
                        raise ValueError("resolved listing does not match the requested identity")
                    self._desired[key] = identity
                await self._subscribe_ticker(self._client, identity)
        return await self.cache.market_snapshot(listings)

    async def wait_for_trigger(
        self, conditions: list[dict[str, Any]], timeout_seconds: float
    ) -> dict[str, Any]:
        await self.start()
        return await self.cache.wait_for_trigger(conditions, timeout_seconds)
