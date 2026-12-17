"""Trade Republic adapter for the existing deterministic execution port."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import NAMESPACE_URL, uuid5

from tradingagents.execution.broker.port import (
    BrokerError,
    BrokerUnknownResult,
    ModeMismatch,
)
from tradingagents.execution.broker.traderepublic.client import (
    FileSessionStore,
    TradeRepublicClient,
    TradeRepublicSession,
    TRSettings,
    default_session_store,
)
from tradingagents.execution.broker.traderepublic.models import TradeRepublicOrderRequest
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    EquityMarketMark,
    MarketClock,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
    StockMarketSnapshot,
    StopSpec,
)

_CID_PREFIX = "ta-"


def _process_id(client_order_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"tradingagents:{client_order_id}"))


def _status(value: str) -> str:
    status = value.strip().lower().replace(" ", "_")
    return {
        "executed": "filled",
        "complete": "filled",
        "completed": "filled",
        "cancelled": "canceled",
        "pending": "accepted",
        "open": "new",
        "partiallyfilled": "partially_filled",
    }.get(status, status)


class TradeRepublicBroker:
    """Synchronous BrokerPort facade over the asynchronous Trade Republic client.

    The adapter never retries writes. When the request crosses the websocket
    boundary and its answer is lost, it reports an unknown result so the shared
    execution store can reconcile before any further action.
    """

    session_timezone = "Europe/Berlin"

    def __init__(
        self,
        *,
        phone: str | None = None,
        client_factory=None,
        operation_timeout_seconds: float | None = 25.0,
        exchange_id: str | None = None,
    ):
        self.phone = phone or os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip()
        self._client_factory = client_factory or self._default_client
        self.operation_timeout_seconds = operation_timeout_seconds
        self.exchange_id = (exchange_id or os.environ.get("TRADINGAGENTS_TR_EXCHANGE", "LSX")).upper()
        if not re.fullmatch(r"[A-Z0-9]{2,8}", self.exchange_id):
            raise ValueError("Trade Republic exchange id is invalid")
        self._deadline = ContextVar(f"tr_confirmation_deadline_{id(self)}", default=None)
        self._account_key: str | None = None

    @staticmethod
    def _default_client():
        phone = os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip() or None
        store_kind = os.environ.get("TRADINGAGENTS_TR_SESSION_STORE", "keyring").strip().lower()
        if store_kind == "file":
            store = default_session_store()
        elif store_kind == "keyring":
            if phone is None:
                raise BrokerError(
                    "set TRADINGAGENTS_TR_PHONE for keyring sessions or select the private file session store"
                )
            store = default_session_store()
        else:
            store = default_session_store()
        if phone is None and not isinstance(store, FileSessionStore):
            raise BrokerError(
                "set TRADINGAGENTS_TR_PHONE for account-keyed sessions or select the private file session store"
            )
        session = TradeRepublicSession(phone, store=store, settings=TRSettings())
        if not session.has_session:
            raise BrokerError("Trade Republic session is missing; sign in with the Trade Republic CLI")
        return TradeRepublicClient(session)

    def configure_operation_timeout(self, seconds: float) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("broker timeout must be finite and positive")
        self.operation_timeout_seconds = float(seconds)

    @contextmanager
    def confirmation_deadline(self, seconds: float):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("broker timeout must be finite and positive")
        deadline = time.monotonic() + seconds
        previous = self._deadline.get()
        token = self._deadline.set(min(previous, deadline) if previous is not None else deadline)
        try:
            yield self
        finally:
            self._deadline.reset(token)

    def _timeout(self) -> float:
        deadline = self._deadline.get()
        remaining = deadline - time.monotonic() if deadline is not None else None
        configured = self.operation_timeout_seconds
        if configured is not None:
            remaining = min(remaining, configured) if remaining is not None else configured
        if remaining is None:
            return 25.0
        if remaining <= 0:
            raise TimeoutError("Trade Republic operation deadline elapsed")
        return remaining

    def _run(self, action):
        async def invoke():
            client = self._client_factory()
            try:
                session = getattr(client, "session", None)
                if session is not None and not session.has_session:
                    raise BrokerError("Trade Republic session is missing; sign in with the CLI")
                return await asyncio.wait_for(action(client), timeout=self._timeout())
            except asyncio.TimeoutError as exc:
                raise BrokerUnknownResult("Trade Republic operation timed out; reconcile before retry") from exc
            finally:
                close = getattr(client, "aclose", None)
                if callable(close):
                    await close()

        try:
            return asyncio.run(invoke())
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" in str(exc):
                raise BrokerError("Trade Republic BrokerPort must run outside an active event loop") from None
            raise

    @staticmethod
    def capabilities() -> ProtectionCapabilities:
        # Stop-market orders are supported. Trade Republic has no verified
        # first-fill OTO or IOC-limit exit semantics in this adapter.
        return ProtectionCapabilities(position_stops=True, single_order_exit=True)

    def _request_for_intent(self, intent: OrderIntent, order_type: str) -> TradeRepublicOrderRequest:
        if not intent.instrument_isin or not intent.exchange_id or not intent.instrument_currency:
            raise BrokerError(
                "Trade Republic order requires a resolved ISIN, exchange id, and currency"
            )
        if order_type == "limit":
            return TradeRepublicOrderRequest(
                isin=intent.instrument_isin,
                exchange_id=intent.exchange_id,
                side=intent.side.value,
                quantity=intent.qty,
                order_type="limit",
                limit_price=intent.limit_price,
                expiry="gtc" if intent.entry_protection_mode == "post_fill" else "gfd",
                client_process_id=_process_id(intent.client_order_id),
            )
        if order_type == "market":
            return TradeRepublicOrderRequest(
                isin=intent.instrument_isin,
                exchange_id=intent.exchange_id,
                side=intent.side.value,
                quantity=intent.qty,
                order_type="market",
                client_process_id=_process_id(intent.client_order_id),
            )
        raise BrokerError("unsupported Trade Republic order type")

    @staticmethod
    def _acknowledgement(result: dict, intent: OrderIntent, request: TradeRepublicOrderRequest) -> BrokerOrder:
        return BrokerOrder(
            id=result["order_id"],
            client_order_id=intent.client_order_id,
            status="accepted",
            symbol=intent.ticker.strip().upper(),
            instrument_isin=request.isin,
            exchange_id=request.exchange_id,
            side=intent.side,
            qty=float(intent.qty),
            limit_price=float(request.limit_price) if request.limit_price is not None else None,
            order_type=request.order_type,
            time_in_force=request.expiry,
            order_class="simple",
        )

    def snapshot(self) -> BrokerSnapshot:
        async def read(client):
            provider = TradeRepublicProvider(client)
            account = await provider.account_snapshot()
            try:
                clock = await provider.market_clock(self.exchange_id)
            except Exception:
                clock = {"is_open": False, "next_close": None}
            self._account_key = account.account_key
            listing_symbols = [
                (row.instrument.data_symbol or row.instrument.ticker,
                 row.instrument.isin, row.instrument.exchange_id)
                for row in (*account.positions, *account.orders)
                if row.instrument is not None
            ]
            symbol_counts = {
                symbol: len({(isin, exchange) for candidate, isin, exchange in listing_symbols
                             if candidate == symbol})
                for symbol, _isin, _exchange in listing_symbols
            }

            def position_key(instrument) -> str:
                symbol = instrument.data_symbol or instrument.ticker
                if symbol_counts.get(symbol, 0) > 1:
                    return f"{instrument.isin}@{instrument.exchange_id}"
                return symbol

            position_keys = {
                id(row): position_key(row.instrument)
                for row in account.positions
            }
            positions = {position_keys[id(row)]: float(row.quantity) for row in account.positions}
            position_instruments = {
                position_keys[id(row)]: {
                    "ticker": row.instrument.ticker,
                    "isin": row.instrument.isin,
                    "exchange_id": row.instrument.exchange_id,
                    "currency": row.instrument.currency,
                    "listing_currency": row.instrument.listing_currency,
                    "data_symbol": row.instrument.data_symbol,
                }
                for row in account.positions
            }
            position_values = None
            position_avg_prices = None
            if all(row.current_value is not None and row.current_value.currency == "EUR"
                   for row in account.positions):
                position_values = {position_keys[id(row)]: float(row.current_value.amount)
                                   for row in account.positions}
            if all(row.average_price is not None and row.average_price.currency == row.instrument.currency
                   for row in account.positions):
                position_avg_prices = {position_keys[id(row)]: float(row.average_price.amount)
                                       for row in account.positions}
            currencies: dict[str, str] = {}

            def note_currency(instrument) -> None:
                if instrument is not None and instrument.currency:
                    currencies[position_key(instrument).upper()] = instrument.currency

            for row in account.positions:
                if row.instrument.currency:
                    currencies[position_keys[id(row)]] = row.instrument.currency
            orders, complete = [], True
            for row in account.orders:
                note_currency(row.instrument)
                if not row.order_id or row.instrument is None or row.side is None or row.quantity is None:
                    complete = False
                    continue
                is_active = row.status in {"new", "accepted", "open", "partially_filled"}
                order_type = row.order_type or "unknown"
                is_stop = order_type.lower().replace("_", "") == "stopmarket"
                if is_active and (row.order_class not in {None, "simple"} or row.parent_order_id is not None):
                    complete = False
                if is_active and row.side == "buy" and row.limit_price is None:
                    # The gate cannot reserve cash for an open buy with no known limit.
                    complete = False
                if is_active and row.instrument.currency != account.available_cash.currency:
                    # The gate's cash reservation uses account-currency limits.
                    complete = False
                if is_active and not is_stop and row.expiry not in {"gfd", "gtc", "gtd"}:
                    complete = False
                orders.append(BrokerOrder(
                    id=row.order_id,
                    client_order_id=row.client_process_id or f"tr:{row.order_id}",
                    status=_status(row.status),
                    filled_qty=float(row.filled_quantity),
                    symbol=position_key(row.instrument),
                    instrument_isin=row.instrument.isin,
                    exchange_id=row.instrument.exchange_id,
                    side=OrderSide(row.side),
                    qty=float(row.quantity),
                    limit_price=float(row.limit_price) if row.limit_price is not None else None,
                    order_type=("stop" if is_stop else order_type.lower()),
                    stop_price=float(row.stop_price) if row.stop_price is not None else None,
                    time_in_force="gtc" if is_stop else (row.expiry or "unknown"),
                    parent_order_id=row.parent_order_id,
                    order_class=row.order_class,
                    protection_active=True if is_stop else None,
                ))
            return BrokerSnapshot(
                cash=float(account.available_cash.amount),
                equity=float(account.equity.amount) if account.equity is not None else float("nan"),
                equity_estimated=account.equity_is_estimated,
                day_pl=float(account.day_pl.amount) if account.day_pl is not None else float("nan"),
                positions=positions,
                position_values=position_values,
                position_values_estimated=position_values is not None and any(
                    row.current_value_source == "fresh_listing_quote"
                    for row in account.positions
                ),
                open_orders=orders if complete else None,
                market_open=bool(clock["is_open"]),
                account_mode="live",
                currency=account.available_cash.currency,
                account_key=account.account_key,
                session_timezone=self.session_timezone,
                position_avg_prices=position_avg_prices,
                instrument_currencies=currencies,
                position_instruments=position_instruments,
                observed_at=account.observed_at.timestamp(),
            )

        return self._run(read)

    def clock(self) -> MarketClock:
        async def read(client):
            result = await TradeRepublicProvider(client).market_clock(self.exchange_id)
            return MarketClock(is_open=result["is_open"], next_close=result["next_close"])

        return self._run(read)

    def find_order(self, client_order_id: str) -> BrokerOrder | None:
        expected = _process_id(client_order_id)

        async def read(client):
            provider = TradeRepublicProvider(client)
            rows = []
            for terminated in (False, True):
                rows.extend(await provider.orders_snapshot(terminated=terminated))
            matches = [row for row in rows if row.client_process_id == expected]
            by_id = {}
            for row in matches:
                if not row.order_id:
                    raise BrokerUnknownResult("Trade Republic matched an order without a broker order id")
                previous = by_id.get(row.order_id)
                if previous is not None and previous != row:
                    raise BrokerUnknownResult("Trade Republic returned conflicting order observations")
                by_id[row.order_id] = row
            if len(by_id) > 1:
                raise BrokerUnknownResult("Trade Republic client order id matched multiple broker orders")
            if not by_id:
                return None
            row = next(iter(by_id.values()))
            return BrokerOrder(
                id=row.order_id,
                client_order_id=client_order_id,
                status=_status(row.status),
                filled_qty=float(row.filled_quantity),
                symbol=row.instrument.data_symbol if row.instrument else None,
                instrument_isin=row.instrument.isin if row.instrument else None,
                exchange_id=row.instrument.exchange_id if row.instrument else None,
                side=OrderSide(row.side) if row.side else None,
                qty=float(row.quantity) if row.quantity is not None else None,
                limit_price=float(row.limit_price) if row.limit_price is not None else None,
                order_type=("stop" if row.order_type == "stop_market" else row.order_type),
                stop_price=float(row.stop_price) if row.stop_price is not None else None,
                time_in_force=("gtc" if row.order_type == "stop_market" else (row.expiry or "unknown")),
                parent_order_id=row.parent_order_id,
                order_class=row.order_class,
            )

        return self._run(read)

    def _submit(self, intent: OrderIntent, order_type: str) -> BrokerOrder:
        intent = OrderIntent.model_validate(intent.model_dump())
        if intent.mode != "live":
            raise ModeMismatch("Trade Republic account only supports live order mode")
        request = self._request_for_intent(intent, order_type)

        async def submit(client):
            if order_type == "market":
                provider = TradeRepublicProvider(client)
                quote = await provider.quote(request.isin, request.exchange_id)
                executable = quote.ask if intent.side == OrderSide.BUY else quote.bid
                bound = intent.limit_price
                if (intent.side == OrderSide.BUY and executable > bound) or (
                    intent.side == OrderSide.SELL and executable < bound
                ):
                    raise BrokerError("market quote moved outside the approved risk bound")
            result = await client.submit_order(request)
            return self._acknowledgement(result, intent, request)

        return self._run(submit)

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder:
        return self._submit(intent, "limit")

    def submit_market(self, intent: OrderIntent) -> BrokerOrder:
        return self._submit(intent, "market")

    def submit_ioc_exit(self, intent: OrderIntent) -> BrokerOrder:
        raise BrokerError("protection_capability_unsupported: Trade Republic has no verified IOC limit exit")

    def submit_stop(self, stop: StopSpec) -> BrokerOrder:
        stop = StopSpec.model_validate(stop.model_dump())
        if stop.mode != "live":
            raise ModeMismatch("Trade Republic account only supports live stop mode")
        if not stop.instrument_isin or not stop.exchange_id:
            raise BrokerError("Trade Republic stop requires a resolved ISIN and exchange id")
        request = TradeRepublicOrderRequest(
            isin=stop.instrument_isin,
            exchange_id=stop.exchange_id,
            side="sell",
            quantity=stop.qty,
            order_type="stop_market",
            stop_price=stop.stop_price,
            expiry="gtc",
            client_process_id=_process_id(stop.client_order_id),
        )

        async def submit(client):
            account = await client.account()
            account_key = hashlib.sha256(
                str(account.get("securitiesAccountNumber", "")).encode()
            ).hexdigest()[:32]
            if not account.get("securitiesAccountNumber") or account_key != stop.account_key:
                raise ModeMismatch("Trade Republic stop account identity changed")
            result = await client.submit_order(request)
            return BrokerOrder(
                id=result["order_id"],
                client_order_id=stop.client_order_id,
                status="accepted",
                symbol=stop.symbol.strip().upper(),
                instrument_isin=request.isin,
                exchange_id=request.exchange_id,
                side=OrderSide.SELL,
                qty=float(stop.qty),
                order_type="stop",
                stop_price=stop.stop_price,
                time_in_force="gtc",
                order_class="simple",
                protection_active=True,
                activated_at=time.time(),
            )

        return self._run(submit)

    def submit_protected_entry(self, intent: OrderIntent, stop: StopSpec) -> BrokerOrder:
        raise BrokerError("protection_capability_unsupported: Trade Republic native OTO is unavailable")

    def submit_protected_exit(self, intent: OrderIntent, stop: StopSpec,
                              existing_stop_id: str) -> BrokerOrder:
        raise BrokerError("protection_capability_unsupported: Trade Republic atomic stop replacement is unavailable")

    def cancel(self, order_id: str) -> None:
        async def cancel(client):
            await client.cancel_order(order_id)

        self._run(cancel)

    def market_snapshot(self, symbols: list[str], timeout_seconds: float) -> StockMarketSnapshot:
        async def read(client):
            provider = TradeRepublicProvider(client, max_quote_age_seconds=timeout_seconds)
            requested = {symbol.strip().upper() for symbol in symbols}
            if not requested or any(not symbol for symbol in requested):
                raise ValueError("Trade Republic watch symbols are invalid")
            identities_by_symbol = {symbol: {} for symbol in requested}
            for watchlist in await provider.watchlists():
                for identity in watchlist.items:
                    for alias in {identity.ticker.upper(), (identity.data_symbol or "").upper()}:
                        if alias in requested:
                            identities_by_symbol[alias][(identity.isin, identity.exchange_id)] = identity
            unresolved = sorted(symbol for symbol, matches in identities_by_symbol.items() if not matches)
            ambiguous = sorted(symbol for symbol, matches in identities_by_symbol.items() if len(matches) > 1)
            if unresolved:
                raise ValueError("symbols are not present in Trade Republic watchlists: " + ", ".join(unresolved))
            if ambiguous:
                raise ValueError("symbols resolve to multiple Trade Republic instruments: " + ", ".join(ambiguous))
            identities = [next(iter(identities_by_symbol[symbol].values())) for symbol in sorted(requested)]
            marks = {}
            for identity in identities:
                quote = await provider.quote(identity.isin, identity.exchange_id)
                mark = EquityMarketMark(
                    symbol=identity.data_symbol or identity.ticker,
                    bid=float(quote.bid),
                    ask=float(quote.ask),
                    observed_at=quote.observed_at.timestamp(),
                    source="trade_republic",
                )
                marks[mark.symbol] = mark
            return StockMarketSnapshot(quotes=marks)

        return self._run(read)
