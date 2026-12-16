"""Deterministic watch-event discovery for the scoped operator review journal."""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections.abc import Callable
from datetime import date

from tradingagents.dataflows.sec_edgar import SecFiling, fetch_recent_8k_filings
from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import EquityMarketMark, MarketDataSnapshot
from tradingagents.execution.store import ExecutionStore

_SEC_LOCKS: dict[str, threading.Lock] = {}
_SEC_LOCKS_GUARD = threading.Lock()


def _sec_lock(ticker: str) -> threading.Lock:
    with _SEC_LOCKS_GUARD:
        return _SEC_LOCKS.setdefault(ticker, threading.Lock())


def _finite_timestamp(value) -> float | None:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        return None
    return float(value)


def _monitor_started_at(store: ExecutionStore, account_key: str, mode: str, now: float) -> float:
    started_at, _created = store.arm_review_event_monitoring(
        account_key, mode, started_at=now,
    )
    return started_at


def _position_listings(position_instruments: dict | None, ticker: str) -> list[dict]:
    if not isinstance(position_instruments, dict):
        return []
    matches = {}
    for key, raw in position_instruments.items():
        if not isinstance(raw, dict):
            continue
        symbols = {str(value).strip().upper() for value in (
            key, raw.get("ticker"), raw.get("data_symbol"),
        ) if isinstance(value, str) and value.strip()}
        isin, exchange = raw.get("isin"), raw.get("exchange_id")
        if ticker not in symbols or not isinstance(isin, str) or not isinstance(exchange, str):
            continue
        matches[(isin.strip().upper(), exchange.strip().upper())] = raw
    return list(matches.values())


def _record_review_event(
    store: ExecutionStore,
    audit,
    *,
    account_key: str,
    mode: str,
    ticker: str,
    listing: dict,
    kind: str,
    source_id: str,
    event_at: float,
    observed_at: float,
    expires_at: float,
    reason: str,
) -> dict | None:
    identity = f"{account_key}\0{mode}\0{listing['isin']}\0{listing['exchange_id']}\0{kind}\0{source_id}"
    event_id = "review-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:48]
    if store.get_review_event(account_key, mode, event_id) is not None:
        return None
    created = store.record_review_event(
        account_key=account_key,
        mode=mode,
        event_id=event_id,
        isin=listing["isin"],
        exchange_id=listing["exchange_id"],
        reason=reason[:500],
        observed_at=observed_at,
        expires_at=expires_at,
    )
    if not created:
        return None
    result = {
        "event_id": event_id,
        "ticker": ticker,
        "isin": listing["isin"],
        "exchange_id": listing["exchange_id"],
        "kind": kind,
        "source_id": source_id,
        "event_at": event_at,
        "observed_at": observed_at,
        "expires_at": expires_at,
        "reason": reason[:500],
    }
    audit.append("review_event_created", {"account_key": account_key, "mode": mode, **result})
    return result


def scan_sec_filings(
    config: ExecutionConfig,
    store: ExecutionStore,
    audit,
    *,
    account_key: str,
    mode: str,
    positions: dict[str, float],
    position_instruments: dict | None = None,
    now: float | None = None,
    session_date: str,
    sec_fetcher: Callable | None = None,
) -> list[dict]:
    """Record fresh SEC filings as review events; never starts analysis or dispatch."""
    policy = config.watch.review_event_policy if config.watch is not None else None
    if policy is None or not policy.enabled:
        return []
    observed_at = time.time() if now is None else _finite_timestamp(now)
    if observed_at is None:
        raise ValueError("event scan time must be finite and non-negative")
    try:
        date.fromisoformat(session_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("event session date must be YYYY-MM-DD") from exc
    if not isinstance(positions, dict):
        raise ValueError("event positions must be a mapping")

    eligible = []
    for ticker, quantity in positions.items():
        if not isinstance(ticker, str):
            continue
        symbol = ticker.strip().upper()
        if (symbol in config.universe and isinstance(quantity, (int, float))
                and not isinstance(quantity, bool) and math.isfinite(quantity) and quantity > 0):
            eligible.append(symbol)
    started_at = _monitor_started_at(store, account_key, mode, observed_at)
    if not eligible:
        return []
    fetch = sec_fetcher or fetch_recent_8k_filings
    created = []
    for ticker in sorted(set(eligible)):
        try:
            filings = bounded_read(
                lambda symbol=ticker: fetch(
                    symbol, after=started_at,
                    max_age_seconds=config.watch.interval_seconds,
                ),
                config.watch.provider_timeout_seconds,
                _sec_lock(ticker),
            )
        except Exception as exc:
            audit.append("review_event_source_failed", {
                "source": "sec", "ticker": ticker,
                "error_class": type(exc).__name__, "observed_at": observed_at,
            })
            continue

        listings = _position_listings(position_instruments, ticker)
        for filing in filings:
            if not isinstance(filing, SecFiling) or filing.form not in {"8-K", "8-K/A"}:
                continue
            accepted_at = _finite_timestamp(filing.accepted_at)
            if accepted_at is None or accepted_at <= started_at or accepted_at > observed_at:
                continue
            if not listings:
                audit.append("review_event_skipped", {
                    "account_key": account_key, "mode": mode, "ticker": ticker,
                    "kind": "sec_8k", "reason": "exact_listing_unavailable",
                    "observed_at": observed_at,
                })
                continue
            reason = f"SEC {filing.form} filed; accession={filing.accession}"
            for listing in listings:
                result = _record_review_event(
                    store, audit, account_key=account_key, mode=mode, ticker=ticker,
                    listing=listing, kind="sec_8k", source_id=filing.accession,
                    event_at=accepted_at, observed_at=observed_at,
                    expires_at=observed_at + policy.cooldown_hours * 3600,
                    reason=reason,
                )
                if result is not None:
                    created.append(result)
    return created


def scan_gap_events(
    config: ExecutionConfig,
    store: ExecutionStore,
    audit,
    *,
    account_key: str,
    mode: str,
    positions: dict[str, float],
    market_snapshot: MarketDataSnapshot,
    now: float,
    session_date: str,
    position_instruments: dict | None = None,
) -> list[dict]:
    """Record strict, validated price gaps as scoped events for external review."""
    policy = config.watch.review_event_policy if config.watch is not None else None
    if policy is None or not policy.enabled:
        return []
    observed_at = _finite_timestamp(now)
    if observed_at is None:
        raise ValueError("gap scan time must be finite and non-negative")
    if not isinstance(market_snapshot, MarketDataSnapshot):
        raise ValueError("gap scan requires a market data snapshot")
    try:
        date.fromisoformat(session_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("event session date must be YYYY-MM-DD") from exc

    created = []
    eligible = sorted({
        ticker.strip().upper() for ticker, quantity in positions.items()
        if isinstance(ticker, str) and ticker.strip().upper() in config.universe
        and isinstance(quantity, (int, float)) and not isinstance(quantity, bool)
        and math.isfinite(quantity) and quantity > 0
    })
    for ticker in eligible:
        mark = market_snapshot.quotes.get(ticker)
        reason = None
        if mark is None:
            provider_error = market_snapshot.errors.get(ticker)
            reason = {
                "stale": "stale_quote", "future": "future_quote",
                "invalid": "invalid_quote", "missing": "quote_missing",
                "unavailable": "quote_unavailable", "timeout": "quote_timeout",
            }.get(provider_error, "quote_missing")
        elif not isinstance(mark, EquityMarketMark) or mark.symbol != ticker or any(
            _finite_timestamp(value) is None or value <= 0
            for value in (mark.bid, mark.ask, mark.observed_at)
        ) or mark.ask < mark.bid:
            reason = "invalid_quote"
        else:
            age = observed_at - mark.observed_at
            if age < 0:
                reason = "future_quote"
            elif age > config.watch.max_quote_age_seconds:
                reason = "stale_quote"
            elif mark.previous_close is None:
                reason = "previous_close_missing"
            elif _finite_timestamp(mark.previous_close) is None or mark.previous_close <= 0:
                reason = "invalid_quote"
        if reason is not None:
            audit.append("review_event_skipped", {
                "account_key": account_key, "mode": mode, "ticker": ticker,
                "kind": "gap", "reason": reason, "observed_at": observed_at,
            })
            continue

        midpoint = (mark.bid + mark.ask) / 2
        delta = midpoint - mark.previous_close
        move_pct = delta / mark.previous_close * 100
        threshold_amount = mark.previous_close * policy.gap_threshold_pct / 100
        if abs(delta) <= threshold_amount:
            audit.append("review_event_skipped", {
                "account_key": account_key, "mode": mode, "ticker": ticker,
                "kind": "gap", "reason": "below_gap_threshold",
                "observed_at": observed_at, "move_pct": move_pct,
                "threshold_pct": policy.gap_threshold_pct,
            })
            continue
        listings = _position_listings(position_instruments, ticker)
        if not listings:
            audit.append("review_event_skipped", {
                "account_key": account_key, "mode": mode, "ticker": ticker,
                "kind": "gap", "reason": "exact_listing_unavailable",
                "observed_at": observed_at,
            })
            continue
        source_id = f"{ticker}:{session_date}"
        event_reason = f"Validated gap {move_pct:+.2f}% from previous close; source={mark.source}"
        details = {
            "bid": mark.bid, "ask": mark.ask, "midpoint": midpoint,
            "previous_close": mark.previous_close, "move_pct": move_pct,
            "threshold_pct": policy.gap_threshold_pct, "quote_at": mark.observed_at,
            "quote_source": mark.source,
        }
        for listing in listings:
            result = _record_review_event(
                store, audit, account_key=account_key, mode=mode, ticker=ticker,
                listing=listing, kind="gap", source_id=source_id,
                event_at=mark.observed_at, observed_at=observed_at,
                expires_at=observed_at + policy.cooldown_hours * 3600,
                reason=event_reason,
            )
            if result is not None:
                result.update(details)
                created.append(result)
    return created
