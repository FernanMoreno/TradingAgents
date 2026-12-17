"""Normalize Trade Republic websocket and watchlist responses into domain models."""

from __future__ import annotations

import hashlib
import math
import time
from datetime import datetime, time as day_time, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.execution.broker.traderepublic.models import (
    AccountSnapshot,
    Candle,
    InstrumentIdentity,
    MoneyAmount,
    OrderSnapshot,
    PositionSnapshot,
    QuoteSnapshot,
    WatchlistSnapshot,
    parse_decimal,
)


def _mapping(value: Any, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"Trade Republic {label} response is malformed")
    return value


def _sequence(value: Any, label: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"Trade Republic {label} list is malformed")
    return value


def _first(data: dict, *keys: str, default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _money(value: Any, label: str, *, fallback_currency: str | None = None) -> MoneyAmount:
    if isinstance(value, (int, float, str, Decimal)) and not isinstance(value, bool):
        if fallback_currency is None:
            raise ValueError(f"Trade Republic {label} currency is missing")
        amount = parse_decimal(value, label)
        return MoneyAmount(amount=amount, currency=fallback_currency.upper())
    data = _mapping(value, label)
    amount = _first(data, "amount", "value", "total", "available", "price")
    currency = _first(data, "currency", "currencyId", "currencyCode", default=fallback_currency)
    if amount is None or not isinstance(currency, str) or not currency.strip():
        raise ValueError(f"Trade Republic {label} amount or currency is missing")
    return MoneyAmount(amount=parse_decimal(amount, label), currency=currency.strip().upper())


def _optional_money(value: Any, label: str, *, fallback_currency: str | None = None) -> MoneyAmount | None:
    """Keep a valid amount unknown when no reliable currency is available."""
    if value is None:
        return None
    if isinstance(value, dict):
        currency = _first(value, "currency", "currencyId", "currencyCode", default=fallback_currency)
        amount = _first(value, "amount", "value", "total", "available", "price")
    else:
        currency = fallback_currency
        amount = value
    if isinstance(currency, str) and currency.strip():
        return _money(value, label, fallback_currency=fallback_currency)
    parse_decimal(amount, label)
    return None


def _currency_code(value: Any) -> str | None:
    if isinstance(value, dict):
        value = _first(value, "currency", "currencyId", "currencyCode", "code")
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return None


def _instrument_currency(data: dict, core: dict) -> str | None:
    listings = data.get("listings")
    has_listing_metadata = isinstance(listings, list) and bool(listings)
    listing_currencies = [
        _currency_code(_first(listing, "currency", "currencyId", "currencyCode"))
        if isinstance(listing, dict) else None
        for listing in listings
    ] if isinstance(listings, list) else []
    known_listing_currencies = {currency for currency in listing_currencies if currency}
    listings_are_complete = bool(listing_currencies) and all(listing_currencies)

    explicit = _currency_code(_first(
        data, "currency", "currencyId", "currencyCode",
        "core.currency", "core.currencyId", "core.currencyCode",
        default=_first(core, "currency", "currencyId", "currencyCode"),
    ))
    if explicit is not None:
        if has_listing_metadata and not listings_are_complete:
            return None
        if known_listing_currencies and known_listing_currencies != {explicit}:
            return None
        return explicit

    notional_currency = _currency_code(_first(
        data, "notionalCurrency", "core.notionalCurrency",
        default=_first(core, "notionalCurrency"),
    ))
    if notional_currency is not None and (
        not has_listing_metadata
        or (listings_are_complete and known_listing_currencies == {notional_currency})
    ):
        return notional_currency
    if listings_are_complete and len(known_listing_currencies) == 1:
        return next(iter(known_listing_currencies))
    return None


def _listing_currency(data: dict, exchange_id: str | None) -> str | None:
    """Return currency only when one listing explicitly matches this exchange."""
    if not exchange_id or not isinstance(data.get("listings"), list):
        return None
    exchange = exchange_id.strip().upper()
    exchanges = data.get("exchangeIds")
    if isinstance(exchanges, list):
        known_exchanges = {
            str(item.get("slug") or item.get("id") or "").strip().upper()
            if isinstance(item, dict) else str(item).strip().upper()
            for item in exchanges
        }
        if known_exchanges and exchange not in known_exchanges:
            return None
    matches = []
    for listing in data["listings"]:
        if not isinstance(listing, dict):
            continue
        listing_exchange = _first(
            listing, "exchangeId", "exchange", "exchange_id", "slug",
        )
        if isinstance(listing_exchange, str) and listing_exchange.strip().upper() == exchange:
            matches.append(_currency_code(_first(
                listing, "currency", "currencyId", "currencyCode",
            )))
    if len(matches) != 1:
        return None
    currency = matches[0]
    if currency is None or len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        return None
    return currency


def _order_type(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().lower().replace("-", "").replace("_", "")
    return {
        "stopmarket": "stop_market",
        "market": "market",
        "limit": "limit",
    }.get(normalized, value.strip().lower())


def _order_expiry(value: Any, order_type: str | None) -> str | None:
    if isinstance(value, dict):
        value = _first(value, "type", "mode", "value")
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
        result = {
            "day": "gfd", "good_for_day": "gfd", "gfd": "gfd",
            "good_til_cancelled": "gtc", "good_until_cancelled": "gtc", "gtc": "gtc",
            "good_til_date": "gtd", "good_until_date": "gtd", "gtd": "gtd",
        }.get(normalized)
        if result is not None:
            return result
        return normalized
    if order_type == "market":
        return "gfd"
    if order_type == "stop_market":
        return "gtc"
    return None


def _order_number(value: Any, label: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = _first(value, "amount", "value", "price")
    return parse_decimal(value, label)


def _instrument(raw: Any, *, fallback_isin: str | None = None,
                fallback_exchange: str | None = None) -> InstrumentIdentity:
    data = _mapping(raw, "instrument")
    core = data.get("core") if isinstance(data.get("core"), dict) else {}
    isin = _first(data, "isin", "instrumentId", "id", default=fallback_isin)
    if not isin:
        raise ValueError("Trade Republic instrument ISIN is missing")
    exchange = _first(data, "exchangeId", "exchange", "exchange_id", default=fallback_exchange or "LSX")
    ticker = _first(
        data, "tickerSymbol", "ticker", "symbol", "homeSymbol", "intlSymbol",
        "core.tickerSymbol", "core.ticker",
        default=_first(core, "tickerSymbol", "ticker"),
    )
    name = _first(
        data, "shortName", "name", "officialName", "core.shortName", "core.name",
        "core.officialName",
        default=_first(core, "shortName", "name"),
    )
    currency = _instrument_currency(data, core)
    listing_currency = _listing_currency(data, str(exchange))
    if not ticker:
        raise ValueError("Trade Republic instrument ticker is missing")
    return InstrumentIdentity(
        isin=str(isin), exchange_id=str(exchange), ticker=str(ticker),
        name=str(name) if name else None,
        currency=currency,
        listing_currency=listing_currency,
        data_symbol=str(_first(data, "dataSymbol", "data_symbol", default=ticker)),
    )


def _items(payload: Any, *keys: str) -> list:
    if isinstance(payload, list):
        return payload
    data = _mapping(payload, "list")
    for key in keys:
        if isinstance(data.get(key), list):
            return data[key]
    raise ValueError("Trade Republic list response has no item array")


def _cash_row(payload: Any, label: str, *, currency_hint: str | None = None) -> dict:
    """Select one account cash row without combining currencies or accounts."""
    if isinstance(payload, dict):
        rows = _items(payload, "items", "cash", "balances", "accounts")
    else:
        rows = _sequence(payload, label)
    if not rows:
        raise ValueError(f"Trade Republic {label} response is empty")
    records = [_mapping(row, label) for row in rows]

    target_currency = currency_hint.upper() if currency_hint else None
    if target_currency is None:
        eur_rows = [
            row for row in records
            if str(_first(row, "currency", "currencyId", "currencyCode", default="")).upper() == "EUR"
        ]
        if eur_rows:
            matches = eur_rows
        elif len(records) == 1:
            matches = records
        else:
            raise ValueError(f"Trade Republic {label} response is ambiguous")
    else:
        matches = [
            row for row in records
            if str(_first(row, "currency", "currencyId", "currencyCode", default="")).upper()
            == target_currency
        ]
    if len(matches) != 1:
        raise ValueError(f"Trade Republic {label} response is missing or ambiguous")
    return matches[0]


def _cash_account_number(value: dict) -> str | None:
    account_number = _first(value, "accountNumber", "cashAccountNumber", "accountId")
    return str(account_number) if account_number is not None else None


def _portfolio_positions(payload: Any) -> list:
    """Flatten the current category-grouped compact portfolio response."""
    data = _mapping(payload, "portfolio")
    if "categories" not in data:
        return _items(data, "items", "positions", "portfolio")
    categories = _sequence(data.get("categories"), "portfolio categories")
    positions = []
    for raw_category in categories:
        category = _mapping(raw_category, "portfolio category")
        rows = category.get("positions", [])
        positions.extend(_sequence(rows, "portfolio positions"))
    return positions


def _timestamp(value: Any, label: str) -> datetime:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Trade Republic {label} timestamp is missing")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"Trade Republic {label} timestamp is invalid") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(
                f"Trade Republic {label} timestamp must include a timezone"
            ) from None
        return parsed.astimezone(timezone.utc)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"Trade Republic {label} timestamp is invalid")
    if number > 1e11:
        number /= 1000
    return datetime.fromtimestamp(number, timezone.utc)


def _portfolio_day_change(payload: Any) -> Decimal | None:
    """Find the first and last EUR values in the one-day portfolio chart."""
    value_keys = ("value", "totalValue", "portfolioValue", "netWorth", "equity", "close", "amount")
    time_keys = ("time", "timestamp", "date", "at")
    candidates: list[list[tuple[float, Decimal]]] = []

    def visit(value):
        if isinstance(value, list):
            points = []
            for item in value:
                if not isinstance(item, dict):
                    continue
                stamp = _first(item, *time_keys)
                number = _first(item, *value_keys)
                if stamp is None or number is None:
                    continue
                try:
                    point_time = _timestamp(stamp, "portfolio chart").timestamp()
                    point_value = parse_decimal(number, "portfolio chart value")
                except (ValueError, TypeError, OverflowError):
                    continue
                points.append((point_time, point_value))
            if len(points) >= 2:
                candidates.append(sorted(points, key=lambda row: row[0]))
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            for child in value.values():
                visit(child)

    visit(payload)
    if not candidates:
        return None
    points = max(candidates, key=len)
    return points[-1][1] - points[0][1]


def _clock_from_schedule(payload: Any, exchange_id: str, now: datetime | None = None):
    """Decode current/open and next-close evidence from an exchange schedule."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/Berlin"))
    data = _mapping(payload, "exchange schedule")
    for key in ("isOpen", "openNow", "tradingOpen"):
        if isinstance(data.get(key), bool):
            close = _first(data, "nextClose", "closeAt", "nextCloseTime")
            try:
                close_epoch = _timestamp(close, "exchange close").timestamp() if close is not None else None
            except (ValueError, TypeError, OverflowError):
                close_epoch = None
            return data[key], close_epoch

    intervals: list[tuple[datetime, datetime]] = []
    open_keys = ("open", "opens", "start", "from", "openTime", "opensAt", "startTime")
    close_keys = ("close", "closes", "end", "to", "closeTime", "closesAt", "endTime")

    def parse_edge(value):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            instant = _timestamp(value, "exchange schedule")
            return instant.astimezone(ZoneInfo("Europe/Berlin"))
        if not isinstance(value, str):
            return None
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if instant.tzinfo is not None:
                return instant.astimezone(ZoneInfo("Europe/Berlin"))
        except ValueError:
            pass
        try:
            clock = day_time.fromisoformat(value)
        except ValueError:
            return None
        return datetime.combine(local_now.date(), clock, ZoneInfo("Europe/Berlin"))

    def visit(value):
        if isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            opening, closing = _first(value, *open_keys), _first(value, *close_keys)
            if opening is not None and closing is not None:
                opened, closed = parse_edge(opening), parse_edge(closing)
                if opened is not None and closed is not None and closed > opened:
                    weekday = _first(value, "weekday", "dayOfWeek", "day")
                    if weekday is None or str(weekday).lower() in {
                        local_now.strftime("%A").lower(), str(local_now.isoweekday()),
                    }:
                        intervals.append((opened, closed))
            for child in value.values():
                visit(child)

    visit(data)
    current = [closed for opened, closed in intervals if opened <= local_now < closed]
    upcoming = [opened for opened, _ in intervals if opened > local_now]
    next_close = min(current) if current else None
    is_open = bool(current)
    if next_close is None and not is_open and upcoming:
        next_close = None
    return is_open, next_close.timestamp() if next_close is not None else None


class TradeRepublicProvider:
    """Strict read adapter used by CLI, MCP, and the execution broker."""

    def __init__(self, client, *, now=time.time, max_quote_age_seconds: float = 300):
        self.client = client
        self.now = now
        self.max_quote_age_seconds = max_quote_age_seconds

    async def account_snapshot(self) -> AccountSnapshot:
        cash_payload = await self.client.cash()
        total_raw = None
        available_raw = None
        cash_raw = cash_payload if isinstance(cash_payload, dict) else {}
        if isinstance(cash_payload, list):
            total_raw = _cash_row(cash_payload, "cash")
        else:
            cash_raw = _mapping(cash_payload, "cash")
            total_raw = _first(cash_raw, "total", "cash", "balance")
            available_raw = _first(cash_raw, "available", "availableCash", "withdrawable")
            if total_raw is None or available_raw is None:
                # Preserve compatibility with older single-currency snapshots.
                currencies = cash_raw.get("currencies")
                if isinstance(currencies, list) and len(currencies) == 1:
                    currency = _mapping(currencies[0], "cash currency")
                    total_raw = _first(currency, "total", "cash", "amount")
                    available_raw = _first(currency, "available", "availableCash")
        if total_raw is None:
            raise ValueError("Trade Republic cash response is incomplete")

        currency_hint = None
        if isinstance(total_raw, dict):
            currency_hint = _first(total_raw, "currency", "currencyId", "currencyCode")
        if available_raw is None:
            if not hasattr(self.client, "available_cash"):
                raise ValueError("Trade Republic available cash response is unavailable")
            available_payload = await self.client.available_cash()
            available_raw = _cash_row(
                available_payload, "available cash",
                currency_hint=str(currency_hint).upper() if currency_hint else None,
            )
        elif isinstance(available_raw, list):
            available_raw = _cash_row(
                available_raw, "available cash",
                currency_hint=str(currency_hint).upper() if currency_hint else None,
            )
        total_account_number = _cash_account_number(total_raw) if isinstance(total_raw, dict) else None
        available_account_number = (
            _cash_account_number(available_raw) if isinstance(available_raw, dict) else None
        )
        if (total_account_number is not None and available_account_number is not None
                and total_account_number != available_account_number):
            raise ValueError("Trade Republic cash account rows do not match")
        total_cash = _money(total_raw, "total cash", fallback_currency=currency_hint)
        available_cash = _money(available_raw, "available cash", fallback_currency=total_cash.currency)
        if available_cash.currency != total_cash.currency:
            raise ValueError("Trade Republic cash currencies do not match")

        portfolio_raw = await self.client.portfolio()
        positions: list[PositionSnapshot] = []
        for raw in _portfolio_positions(portfolio_raw):
            item = _mapping(raw, "position")
            identity_raw = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
            fallback_isin = _first(item, "isin", "instrumentId")
            instrument_loaded = False
            try:
                instrument = _instrument(
                    identity_raw,
                    fallback_isin=str(fallback_isin) if fallback_isin else None,
                    fallback_exchange=_first(item, "exchangeId", "exchange"),
                )
            except ValueError:
                if not fallback_isin or not hasattr(self.client, "instrument"):
                    raise
                instrument = await self.instrument(str(fallback_isin))
                instrument_loaded = True
            quantity = parse_decimal(
                _first(item, "quantity", "size", "qty", "netSize"), "position quantity",
            )
            if quantity < 0:
                raise ValueError("Trade Republic position quantity cannot be negative")
            value_raw = _first(item, "currentValue", "marketValue", "value")
            average_raw = _first(
                item, "averagePrice", "averageEntryPrice", "avgPrice", "averageBuyIn",
            )
            current_value = None
            current_value_source = None
            current_value_observed_at = None
            if value_raw is not None:
                current_value = _money(
                    value_raw, "position value", fallback_currency=total_cash.currency,
                )
                current_value_source = "broker_reported"
            else:
                asset_type = str(item.get("instrumentType") or "").strip().lower()
                unit_priced = asset_type in {"stock", "fund", "etf", "crypto", "cryptocurrency"}
                has_special_terms = item.get("bondInfo") is not None or item.get("derivativeInfo") is not None
                if (unit_priced and not has_special_terms and not instrument.listing_currency
                        and not instrument_loaded and hasattr(self.client, "instrument")):
                    instrument = await self.instrument(instrument.isin, instrument.exchange_id)
                    instrument_loaded = True
                if unit_priced and not has_special_terms and instrument.listing_currency:
                    try:
                        quote = await self.quote_for_identity(instrument)
                    except Exception:
                        # Quote enrichment is optional; preserve the account read and unknown value.
                        quote = None
                    if (quote is not None and quote.last is not None and quote.currency
                            and quote.last_observed_at is not None):
                        current_value = MoneyAmount(
                            amount=quantity * quote.last,
                            currency=quote.currency,
                        )
                        current_value_source = "fresh_listing_quote"
                        current_value_observed_at = quote.last_observed_at
            average_price = _optional_money(
                average_raw, "average price", fallback_currency=instrument.currency,
            )
            positions.append(PositionSnapshot(
                instrument=instrument,
                quantity=quantity,
                current_value=current_value,
                current_value_source=current_value_source,
                current_value_observed_at=current_value_observed_at,
                average_price=average_price,
            ))

        orders = await self.orders_snapshot()

        account_key = None
        if hasattr(self.client, "account"):
            account = await self.client.account()
            securities_number = account.get("securitiesAccountNumber") if isinstance(account, dict) else None
            if securities_number:
                account_key = hashlib.sha256(str(securities_number).encode()).hexdigest()[:32]

        equity_amount = total_cash.amount
        equity_complete = total_cash.currency == "EUR"
        for position in positions:
            if position.current_value is None or position.current_value.currency != total_cash.currency:
                equity_complete = False
                break
            equity_amount += position.current_value.amount
        equity = MoneyAmount(amount=equity_amount, currency=total_cash.currency) if equity_complete else None
        equity_is_estimated = equity is not None and any(
            position.current_value_source == "fresh_listing_quote" for position in positions
        )

        day_pl = None
        direct_pl = _first(cash_raw, "dayPL", "dailyPnl", "dayProfitLoss", "dailyProfitLoss")
        if direct_pl is not None:
            day_pl = _money(direct_pl, "daily P&L", fallback_currency=total_cash.currency)
        elif hasattr(self.client, "portfolio_chart"):
            try:
                chart = await self.client.portfolio_chart(range_="1d", currency=total_cash.currency)
                chart_change = _portfolio_day_change(chart)
                if chart_change is not None:
                    day_pl = MoneyAmount(amount=chart_change, currency=total_cash.currency)
            except (RuntimeError, ValueError, TypeError, KeyError):
                # Missing chart evidence is retained as unavailable; execution must fail closed.
                day_pl = None

        return AccountSnapshot(
            available_cash=available_cash,
            total_cash=total_cash,
            positions=positions,
            orders=orders,
            observed_at=datetime.fromtimestamp(float(self.now()), timezone.utc),
            account_key=account_key,
            equity=equity,
            equity_is_estimated=equity_is_estimated,
            day_pl=day_pl,
        )

    async def orders_snapshot(self, *, terminated: bool = False) -> list[OrderSnapshot]:
        orders_raw = await self.client.orders(terminated=terminated)
        orders: list[OrderSnapshot] = []
        for raw in _items(orders_raw, "items", "orders"):
            item = _mapping(raw, "order")
            isin = _first(item, "instrumentId", "isin")
            raw_instrument = item.get("instrument")
            if raw_instrument:
                instrument = _instrument(raw_instrument, fallback_isin=str(isin))
            elif isin and hasattr(self.client, "instrument"):
                instrument = await self.instrument(str(isin))
            else:
                instrument = None
            side = _first(item, "side", "type")
            side = side.lower() if isinstance(side, str) and side.lower() in {"buy", "sell"} else None
            amount = _first(item, "quantity", "size", "qty")
            filled = _first(item, "filledQuantity", "filledSize", "filled_qty")
            if filled is None and isinstance(item.get("executions"), list):
                filled = sum(
                    (parse_decimal(_first(execution, "size", "quantity", default=0), "execution size")
                     for execution in item["executions"] if isinstance(execution, dict)),
                    Decimal("0"),
                )
            if filled is None:
                filled = 0
            raw_type = _first(item, "orderType", "mode")
            order_type = _order_type(raw_type)
            parameters = item.get("parameters") if isinstance(item.get("parameters"), dict) else {}
            limit = _first(item, "limit", "limitPrice", "limit_price",
                           default=_first(parameters, "limit", "limitPrice"))
            stop = _first(item, "stop", "stopPrice", "stop_price", "triggerPrice",
                          default=_first(parameters, "stop", "stopPrice", "triggerPrice"))
            expiry = _first(item, "expiry", "validity", "timeInForce")
            order_class = _first(item, "orderClass", "order_class", "class")
            parent_id = _first(item, "parentOrderId", "parent_order_id", "parentId")
            orders.append(OrderSnapshot(
                order_id=str(_first(item, "orderId", "id", default="")),
                status=str(_first(item, "status", default="unknown")).lower(),
                instrument=instrument,
                side=side,
                quantity=parse_decimal(amount, "order quantity") if amount is not None else None,
                filled_quantity=parse_decimal(filled, "filled quantity"),
                order_type=order_type,
                limit_price=_order_number(limit, "limit price"),
                stop_price=_order_number(stop, "stop price"),
                expiry=_order_expiry(expiry, order_type),
                order_class=str(order_class).strip().lower() if order_class else "simple",
                parent_order_id=str(parent_id) if parent_id else None,
                client_process_id=str(item["clientProcessId"]) if item.get("clientProcessId") else None,
            ))

        return orders

    async def market_clock(self, exchange_id: str = "LSX", *, now: datetime | None = None):
        if not hasattr(self.client, "exchange_schedule"):
            raise ValueError("Trade Republic exchange schedule is unavailable")
        schedule = await self.client.exchange_schedule(exchange_id)
        is_open, next_close = _clock_from_schedule(schedule, exchange_id, now)
        return {"is_open": is_open, "next_close": next_close, "exchange_id": exchange_id}

    async def watchlists(self) -> list[WatchlistSnapshot]:
        raw_lists = _items(await self.client.watchlists(), "data", "items", "watchlists")
        result = []
        for raw in raw_lists:
            item = _mapping(raw, "watchlist")
            list_id = _first(item, "id", "watchlistId")
            if not isinstance(list_id, str) or not list_id:
                raise ValueError("Trade Republic watchlist id is missing")
            items_raw = _items(await self.client.watchlist_items(list_id), "items", "data")
            instruments = []
            for entry in items_raw:
                entry = _mapping(entry, "watchlist item")
                isin = _first(entry, "isin", "instrumentId")
                try:
                    instrument = _instrument(entry, fallback_isin=isin)
                except ValueError as exc:
                    if "ticker is missing" not in str(exc) or not isin or not hasattr(self.client, "instrument"):
                        raise
                    instrument = await self.instrument(str(isin))
                instruments.append(instrument)
            result.append(WatchlistSnapshot(
                id=list_id,
                name=str(_first(item, "name", "title", default="")),
                items=instruments,
            ))
        return result

    async def instrument(self, isin: str, exchange_id: str | None = None) -> InstrumentIdentity:
        raw = await self.client.instrument(isin)
        return _instrument(raw, fallback_isin=isin, fallback_exchange=exchange_id)

    async def search(self, query: str, *, asset_type: str = "stock", page: int = 1,
                     page_size: int = 20) -> list[InstrumentIdentity]:
        if (not isinstance(query, str) or not query.strip() or asset_type not in
                {"stock", "fund", "derivative", "crypto", "bond"}):
            raise ValueError("Trade Republic search query or asset type is invalid")
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("Trade Republic search pagination is invalid")
        if not hasattr(self.client, "search"):
            raise ValueError("Trade Republic instrument search is unavailable")
        raw = await self.client.search(query, asset_type=asset_type, page=page, page_size=page_size)
        rows = _items(raw, "items", "results", "instruments", "data")
        results, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            candidate = row.get("instrument") if isinstance(row.get("instrument"), dict) else row
            try:
                identity = _instrument(candidate)
            except ValueError:
                continue
            key = identity.isin, identity.exchange_id
            if key not in seen:
                seen.add(key)
                results.append(identity)
        return results

    async def quote(self, isin: str, exchange_id: str | None = None) -> QuoteSnapshot:
        instrument = await self.instrument(isin, exchange_id)
        return await self.quote_for_identity(instrument)

    async def quote_for_identity(self, instrument: InstrumentIdentity) -> QuoteSnapshot:
        """Fetch a quote when the exact instrument identity is already resolved."""
        raw = _mapping(await self.client.ticker(instrument.isin, instrument.exchange_id), "quote")
        bid_raw = raw.get("bid")
        ask_raw = raw.get("ask")
        last_raw = raw.get("last")
        bid_entry = _mapping(bid_raw, "bid")
        ask_entry = _mapping(ask_raw, "ask")
        bid = parse_decimal(bid_entry.get("price"), "bid")
        ask = parse_decimal(ask_entry.get("price"), "ask")
        last = None
        if isinstance(last_raw, dict) and last_raw.get("price") is not None:
            last = parse_decimal(last_raw["price"], "last")
        stamp = None
        last_observed_at = None
        if isinstance(last_raw, dict):
            stamp = _first(last_raw, "time", "timestamp")
            if stamp is not None:
                last_observed_at = _timestamp(stamp, "last quote")
        if stamp is None:
            stamp = _first(ask_entry, "time", "timestamp", default=_first(bid_entry, "time", "timestamp"))
        observed_at = _timestamp(stamp, "quote")
        age = float(self.now()) - observed_at.timestamp()
        if age < -30 or age > self.max_quote_age_seconds:
            raise ValueError("Trade Republic quote is stale or future-dated")
        return QuoteSnapshot(
            instrument=instrument,
            bid=bid,
            ask=ask,
            last=last,
            currency=instrument.listing_currency,
            last_observed_at=last_observed_at,
            observed_at=observed_at,
        )

    async def candles(self, isin: str, range_: str = "1y", exchange_id: str | None = None) -> list[Candle]:
        raw = await self.client.history(isin, range_, exchange_id)
        rows = _items(raw, "candles", "items", "history", "aggregateHistory")
        result = []
        for row in rows:
            item = _mapping(row, "candle")
            stamp = _first(item, "time", "timestamp", "date")
            result.append(Candle(
                timestamp=_timestamp(stamp, "candle"),
                open=parse_decimal(item.get("open"), "candle open"),
                high=parse_decimal(item.get("high"), "candle high"),
                low=parse_decimal(item.get("low"), "candle low"),
                close=parse_decimal(item.get("close"), "candle close"),
                volume=parse_decimal(_first(item, "volume", "size", default=0), "candle volume"),
            ))
        if not result:
            raise ValueError("Trade Republic candle response is empty")
        ordered = sorted(result, key=lambda candle: candle.timestamp)
        if len({c.timestamp for c in ordered}) != len(ordered):
            raise ValueError("Trade Republic candle timestamps are duplicated")
        return ordered
