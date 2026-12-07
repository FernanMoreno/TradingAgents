"""Deterministic event source scanning and the durable reanalysis queue boundary.

This module deliberately does not import or construct an analysis graph. It
records observations only; the CLI dispatcher later sends admitted jobs through
the ordinary execution runner.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import date

from tradingagents.dataflows.sec_edgar import SecFiling, fetch_recent_8k_filings
from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.budget import (
    analyses_on_session,
    daily_plan_reserve_remaining,
    event_budget_decision,
    new_york_session_date,
)
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import EquityMarketMark, MarketDataSnapshot
from tradingagents.execution.store import ExecutionStore

_SEC_LOCKS: dict[str, threading.Lock] = {}
_SEC_LOCKS_GUARD = threading.Lock()


def _sec_lock(ticker: str) -> threading.Lock:
    with _SEC_LOCKS_GUARD:
        return _SEC_LOCKS.setdefault(ticker, threading.Lock())


class SerialReanalysisWorker:
    """A wake-driven, single-threaded job worker kept separate from daemon passes."""

    def __init__(self, dispatch_one: Callable[[], bool], *, once: bool = False,
                 on_error: Callable[[Exception], None] | None = None):
        self._dispatch_one = dispatch_one
        self._once = once
        self._on_error = on_error
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="event-reanalysis-worker", daemon=True,
        )

    @property
    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread.ident is not None:
            self._thread.join(timeout)

    def shutdown(self, timeout: float | None = None) -> None:
        self._stop.set()
        self._wake.set()
        self.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                return
            while not self._stop.is_set():
                try:
                    processed = self._dispatch_one()
                except Exception as exc:
                    processed = False
                    if self._on_error is not None:
                        with suppress(Exception):
                            self._on_error(exc)
                if self._once or not processed:
                    if self._once:
                        return
                    break


def _finite_timestamp(value) -> float | None:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        return None
    return float(value)


def _armed_at(store: ExecutionStore, account_key: str, mode: str, now: float) -> float:
    armed_at, _created = store.arm_event_reanalysis(
        account_key, mode, armed_at=now,
    )
    return armed_at


def _analysis_watermark(audit, ticker: str, armed_at: float) -> float:
    latest = None
    for event in audit.events():
        if event.get("type") != "analysis_started":
            continue
        payload = event.get("payload") or {}
        if payload.get("ticker", "").strip().upper() != ticker:
            continue
        candidate = _finite_timestamp(payload.get("analysis_at"))
        if candidate is None:
            candidate = _finite_timestamp(event.get("at"))
        if candidate is not None and (latest is None or candidate > latest):
            latest = candidate
    return latest if latest is not None else armed_at


def _audit_trigger(audit, *, account_key: str, mode: str, ticker: str,
                   filing: SecFiling, observed_at: float, session_date: str,
                   result: dict, reason: str | None = None) -> None:
    audit.append("event_trigger", {
        "account_key": account_key, "mode": mode, "trigger_id": result["trigger_id"],
        "ticker": ticker, "kind": "sec_8k", "source_id": filing.accession,
        "event_at": filing.accepted_at, "observed_at": observed_at,
        "observed_session_date": session_date, "outcome": result["outcome"],
        "reason": reason,
    })


def scan_sec_filings(config: ExecutionConfig, store: ExecutionStore, audit, *,
                     account_key: str, mode: str, positions: dict[str, float],
                     now: float | None = None, session_date: str,
                     sec_fetcher: Callable | None = None) -> list[dict]:
    """Queue fresh SEC filings for positive holdings in the configured universe.

    The first opt-in pass establishes a durable audit watermark. Later passes
    use the newest per-ticker ``analysis_started`` event; no historical filing
    is backfilled when a ticker has not yet been analyzed.
    """
    policy = config.watch.event_reanalysis if config.watch is not None else None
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
    armed_at = _armed_at(store, account_key, mode, observed_at)
    if not eligible:
        return []
    fetch = sec_fetcher or fetch_recent_8k_filings
    created = []
    for ticker in sorted(set(eligible)):
        watermark = _analysis_watermark(audit, ticker, armed_at)

        def fetch_filings(symbol=ticker, accepted_after=watermark):
            return fetch(
                symbol, after=accepted_after,
                max_age_seconds=config.watch.interval_seconds,
            )

        try:
            filings = bounded_read(
                fetch_filings,
                config.watch.provider_timeout_seconds, _sec_lock(ticker),
            )
        except Exception as exc:
            audit.append("event_trigger_source_failed", {
                "source": "sec", "ticker": ticker,
                "error_class": type(exc).__name__, "observed_at": observed_at,
            })
            continue

        for filing in filings:
            if not isinstance(filing, SecFiling) or filing.form not in {"8-K", "8-K/A"}:
                continue
            accepted_at = _finite_timestamp(filing.accepted_at)
            if accepted_at is None or accepted_at <= watermark or accepted_at > observed_at:
                continue
            result = store.enqueue_event_trigger(
                account_key=account_key, mode=mode, ticker=ticker, kind="sec_8k",
                source_id=filing.accession, event_at=accepted_at,
                observed_at=observed_at, observed_session_date=session_date,
                details={"form": filing.form, "item_codes": list(filing.item_codes)},
                cooldown_seconds=policy.cooldown_hours * 3600,
            )
            if result["created"]:
                _audit_trigger(audit, account_key=account_key, mode=mode,
                               ticker=ticker, filing=filing, observed_at=observed_at,
                               session_date=session_date, result=result,
                               reason=result.get("reason"))
                if result["outcome"] in {"queued", "merged"}:
                    created.append(result)
    return created


def scan_gap_events(config: ExecutionConfig, store: ExecutionStore, audit, *,
                    account_key: str, mode: str, positions: dict[str, float],
                    market_snapshot: MarketDataSnapshot, now: float,
                    session_date: str) -> list[dict]:
    """Queue strict absolute gaps from the already validated watch market snapshot."""
    policy = config.watch.event_reanalysis if config.watch is not None else None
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
        elif not isinstance(mark, EquityMarketMark) or mark.symbol != ticker or any(_finite_timestamp(value) is None or value <= 0
                 for value in (mark.bid, mark.ask, mark.observed_at)) or mark.ask < mark.bid:
            reason = "invalid_quote"
        else:
            age = observed_at - mark.observed_at
            if age < 0:
                reason = "future_quote"
            elif age > config.watch.max_quote_age_seconds:
                reason = "stale_quote"
            elif mark.previous_close is None:
                reason = "previous_close_missing"
            elif (_finite_timestamp(mark.previous_close) is None
                  or mark.previous_close <= 0):
                reason = "invalid_quote"
        if reason is not None:
            audit.append("event_trigger_skipped", {
                "account_key": account_key, "mode": mode, "ticker": ticker,
                "kind": "gap", "reason": reason, "observed_at": observed_at,
                "observed_session_date": session_date,
            })
            continue

        midpoint = (mark.bid + mark.ask) / 2
        delta = midpoint - mark.previous_close
        move_pct = delta / mark.previous_close * 100
        threshold_amount = mark.previous_close * policy.gap_threshold_pct / 100
        if abs(delta) <= threshold_amount:
            audit.append("event_trigger_skipped", {
                "account_key": account_key, "mode": mode, "ticker": ticker,
                "kind": "gap", "reason": "below_gap_threshold",
                "observed_at": observed_at, "observed_session_date": session_date,
                "midpoint": midpoint, "previous_close": mark.previous_close,
                "move_pct": move_pct, "threshold_pct": policy.gap_threshold_pct,
                "quote_at": mark.observed_at,
            })
            continue
        source_id = f"{ticker}:{session_date}"
        details = {
            "bid": mark.bid, "ask": mark.ask, "midpoint": midpoint,
            "previous_close": mark.previous_close, "move_pct": move_pct,
            "threshold_pct": policy.gap_threshold_pct, "quote_at": mark.observed_at,
            "quote_source": mark.source,
        }
        result = store.enqueue_event_trigger(
            account_key=account_key, mode=mode, ticker=ticker, kind="gap",
            source_id=source_id, event_at=mark.observed_at,
            observed_at=observed_at, observed_session_date=session_date,
            details=details, cooldown_seconds=policy.cooldown_hours * 3600,
        )
        if result["created"]:
            audit.append("event_trigger", {
                "account_key": account_key, "mode": mode,
                "trigger_id": result["trigger_id"], "ticker": ticker,
                "kind": "gap", "source_id": source_id,
                "event_at": mark.observed_at, "observed_at": observed_at,
                "observed_session_date": session_date,
                "outcome": result["outcome"], "reason": result.get("reason"), **details,
            })
            if result["outcome"] in {"queued", "merged"}:
                created.append({**result, "ticker": ticker})
    return created


def record_event_budget_notice(store: ExecutionStore, audit, *, account_key: str,
                               mode: str, session_date: str, at: float, reason: str,
                               event_jobs_used: int, global_cap: int,
                               reserved_analyses: int, notify=None) -> bool:
    """Record and attempt one cap notification per account/mode/session."""
    if not store.reserve_event_budget_notice(
            account_key, mode, session_date, at=at):
        return False
    payload = {
        "account_key": account_key, "mode": mode, "session_date": session_date,
        "reason": reason, "event_jobs_used": event_jobs_used,
        "global_cap": global_cap, "reserved_analyses": reserved_analyses,
        "notification_attempted": notify is not None,
    }
    audit.append("event_reanalysis_budget_notice", payload)
    if notify is not None:
        try:
            notify(
                f"Event reanalysis paused for {session_date}: {reason}; "
                f"{event_jobs_used} event jobs used, {global_cap} analyses/day, "
                f"{reserved_analyses} analyses reserved for the daily plan."
            )
        except Exception as exc:
            audit.append("event_reanalysis_budget_notice_delivery_failed", {
                "account_key": account_key, "mode": mode,
                "session_date": session_date, "error_class": type(exc).__name__,
            })
    return True


def admit_event_job(config: ExecutionConfig, store: ExecutionStore, audit, *,
                    account_key: str, mode: str, session_date: str, run_id: str,
                    plan_order: list[str], now: float, notify=None) -> tuple[bool, str | None, int]:
    """Check one complete event vote set against the shared cap and daily reserve."""
    cap = config.budget.max_analyses_per_day
    if cap is None:
        return False, "global_cap_required", 0
    policy = config.watch.event_reanalysis if config.watch is not None else None
    if policy is None or not policy.enabled:
        return False, "event_reanalysis_disabled", 0
    events = audit.events()
    reserve_order = plan_order
    reserve_run_id = run_id
    for event in reversed(events):
        payload = event.get("payload") or {}
        if (event.get("type") == "run_plan"
                and payload.get("session_date") == session_date
                and isinstance(payload.get("order"), list)
                and isinstance(payload.get("run_id"), str)):
            reserve_order = payload["order"]
            reserve_run_id = payload["run_id"]
            break
    reserve = daily_plan_reserve_remaining(
        events, session_date, reserve_order, config.vote_runs, reserve_run_id,
    )
    used = analyses_on_session(events, session_date)
    quota_stopped = any(
        event.get("type") == "quota_stop"
        and new_york_session_date(event["at"]) == session_date
        for event in events
    )
    if quota_stopped:
        return False, "quota", reserve
    event_jobs_used = sum(
        1 for event in events
        if event.get("type") == "event_reanalysis_started"
        and (event.get("payload") or {}).get("session_date") == session_date
        and (event.get("payload") or {}).get("account_key") == account_key
        and (event.get("payload") or {}).get("mode") == mode
    )
    admitted, reason = event_budget_decision(
        cap=cap, used_analyses=used, vote_runs=config.vote_runs,
        daily_reserve_remaining=reserve, event_jobs_started=event_jobs_used,
        max_event_jobs=policy.max_triggered_reanalyses_per_day,
    )
    if not admitted and reason != "quota":
        record_event_budget_notice(
            store, audit, account_key=account_key, mode=mode,
            session_date=session_date, at=now, reason=reason or "daily_cap",
            event_jobs_used=event_jobs_used, global_cap=cap,
            reserved_analyses=reserve, notify=notify,
        )
    return admitted, reason, reserve
