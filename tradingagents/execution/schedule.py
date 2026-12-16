"""Unattended runs over a list of tickers (US5).

A scheduled run checks the market clock first so a closed market costs no LLM
calls, and one ticker failing (quota, vendor outage) never stops the others.
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from tradingagents.execution.audit import AuditLog

logger = logging.getLogger(__name__)


@dataclass
class RunSummary:
    results: list = field(default_factory=list)   # (ticker, RunOutcome)
    errors: list = field(default_factory=list)    # (ticker, message)
    skipped_reason: str | None = None
    skipped: list = field(default_factory=list)   # (ticker, reason): not started (spec 031)


def _skip(summary: RunSummary, audit: AuditLog, ticker: str, reason: str) -> None:
    audit.append("ticker_skipped", {"ticker": ticker, "reason": reason})
    summary.skipped.append((ticker, reason))


def run_universe(tickers: list[str], run_one: Callable, market_open: Callable[[], bool] | None,
                 audit: AuditLog, governor=None) -> RunSummary:
    """Run ``run_one(ticker)`` for each ticker. ``market_open`` None skips the clock check."""
    summary = RunSummary()
    if market_open is not None and not market_open():
        summary.skipped_reason = "market_closed"
        audit.append("run_skipped", {"reason": "market_closed", "tickers": tickers})
        return summary
    for ticker in tickers:
        if governor is not None and (reason := governor.enter(ticker)):
            _skip(summary, audit, ticker, reason)
            continue
        try:
            summary.results.append((ticker, run_one(ticker)))
        except Exception as exc:  # one ticker's failure must not cost the rest of the run
            message = str(exc) or type(exc).__name__
            logger.warning("scheduled run failed for %s: %s", ticker, message)
            audit.append("ticker_error", {"ticker": ticker, "error": message})
            summary.errors.append((ticker, message))
        finally:
            if governor is not None:
                governor.leave()
    return summary


class OperatorQuotaExhausted(RuntimeError):
    """Stop a scheduled operator session and pause future wakes."""


_SUMMARY_COUNTS = frozenset({"iterations", "triggers", "staged_intents", "refusals"})
_SUMMARY_STOP_REASONS = frozenset({
    "session_complete", "max_session_minutes", "no_triggers", "quota_exhausted",
    "stop_requested", "client_failure", "lease_lost",
})


def operator_wake_scope_id(mandate) -> str:
    identity = f"{mandate.environment}\0{mandate.account_scope}\0{mandate.mandate_id}"
    return "mandate:" + hashlib.sha256(identity.encode()).hexdigest()


def _wake_summary(value) -> dict:
    if not isinstance(value, dict):
        value = {}
    summary = {}
    for key in _SUMMARY_COUNTS:
        count = value.get(key, 0)
        summary[key] = count if type(count) is int and 0 <= count <= 1_000_000 else 0
    reason = value.get("stop_reason")
    summary["stop_reason"] = (
        reason if isinstance(reason, str) and reason in _SUMMARY_STOP_REASONS
        else "unspecified"
    )
    return summary


def run_scheduled_operator_wake(
    *, store, audit, mandate, holder: str, market_clock: Callable,
    invoke: Callable, account_scope_check: Callable[[], bool] | None = None,
    authorization_check: Callable[[], bool] | None = None,
    scheduled_at: float | None = None,
    max_lateness_seconds: float = 120, lease_ttl_seconds: float = 60,
    pause_after_failures: int = 3, quota_window_seconds: int = 3600,
    now: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Run one bounded client wake after clock, expiry, pause, and lease checks.

    ``invoke`` receives a fenced lease check, a monotonic deadline, and a shared
    provider quota callback. Carriers must call the fence before every mutation
    and stop when it returns false.
    """
    from tradingagents.execution.mandate import AgentMandate

    if not isinstance(mandate, AgentMandate):
        raise TypeError("scheduled wake requires a validated mandate")
    if not isinstance(holder, str) or not holder.strip() or len(holder) > 160:
        raise ValueError("scheduled wake holder is invalid")
    if not callable(market_clock) or not callable(invoke):
        raise ValueError("scheduled wake needs a market clock and carrier")
    if (isinstance(max_lateness_seconds, bool) or not isinstance(max_lateness_seconds, (int, float))
            or not math.isfinite(max_lateness_seconds) or max_lateness_seconds < 0):
        raise ValueError("scheduled wake lateness bound is invalid")
    if (type(pause_after_failures) is not int or pause_after_failures < 1
            or type(quota_window_seconds) is not int or quota_window_seconds < 1):
        raise ValueError("scheduled wake circuit-breaker bounds are invalid")

    timestamp = float(now())
    if not math.isfinite(timestamp) or timestamp < 0:
        raise ValueError("scheduled wake clock is invalid")
    scope_id = operator_wake_scope_id(mandate)
    run_id = uuid4().hex
    if scheduled_at is None:
        scheduled_at = timestamp
    if (isinstance(scheduled_at, bool) or not isinstance(scheduled_at, (int, float))
            or not math.isfinite(scheduled_at) or scheduled_at < 0):
        raise ValueError("scheduled wake deadline is invalid")

    def result(status, reason=None, summary=None):
        return {
            "run_id": run_id, "scope_id": scope_id, "mandate_id": mandate.mandate_id,
            "status": status, "reason": reason,
            "summary": summary or _wake_summary(None),
        }

    if timestamp - float(scheduled_at) > float(max_lateness_seconds):
        audit.append("agent_schedule_wake_skipped", {
            "mandate_id": mandate.mandate_id, "reason": "missed_wake",
        })
        return result("missed_wake", "missed_wake")
    state = store.operator_schedule_state(scope_id)
    if state["paused"]:
        return result("schedule_paused", state["pause_reason"])
    instant = datetime.fromtimestamp(timestamp, timezone.utc)
    if not mandate.owner_confirmed or not mandate.is_active(instant):
        audit.append("agent_schedule_wake_skipped", {
            "mandate_id": mandate.mandate_id, "reason": "mandate_expired",
        })
        return result("mandate_expired", "mandate_expired")

    try:
        exchanges = sorted({item.exchange_id for item in mandate.universe})
        clocks = [market_clock(exchange) for exchange in exchanges]
    except Exception:
        audit.append("agent_schedule_wake_skipped", {
            "mandate_id": mandate.mandate_id, "reason": "market_clock_unavailable",
        })
        return result("market_clock_unavailable", "market_clock_unavailable")
    statuses = []
    for clock in clocks:
        is_open = getattr(clock, "is_open", None)
        if isinstance(clock, dict):
            is_open = clock.get("is_open")
        statuses.append(is_open)
    if any(type(status) is not bool for status in statuses):
        reason = "market_clock_unavailable"
        audit.append("agent_schedule_wake_skipped", {
            "mandate_id": mandate.mandate_id, "reason": reason,
        })
        return result(reason, reason)
    if not any(statuses):
        reason = "market_closed"
        audit.append("agent_schedule_wake_skipped", {
            "mandate_id": mandate.mandate_id, "reason": reason,
        })
        return result(reason, reason)

    if account_scope_check is not None:
        try:
            account_matches = account_scope_check()
        except Exception:
            account_matches = False
        if account_matches is not True:
            audit.append("agent_schedule_wake_skipped", {
                "mandate_id": mandate.mandate_id, "reason": "account_scope_mismatch",
            })
            return result("account_scope_mismatch", "account_scope_mismatch")

    if authorization_check is not None:
        try:
            authorized = authorization_check()
        except Exception:
            authorized = False
        if authorized is not True:
            audit.append("agent_schedule_wake_skipped", {
                "mandate_id": mandate.mandate_id,
                "reason": "live_authorization_unavailable",
            })
            return result("live_authorization_unavailable", "live_authorization_unavailable")

    lease = store.acquire_operator_lease(
        scope_type="mandate", scope_id=scope_id, holder=holder,
        ttl_seconds=lease_ttl_seconds, now=timestamp,
    )
    if not lease.get("acquired"):
        return result("lease_held", "lease_held")
    started_at = float(now())
    started_monotonic = float(monotonic())
    deadline = started_monotonic + mandate.max_session_minutes * 60
    stop_heartbeat = threading.Event()
    lost_lease = threading.Event()

    def lease_is_current() -> bool:
        current_time = float(now())
        if not mandate.is_active(datetime.fromtimestamp(current_time, timezone.utc)):
            return False
        return store.operator_lease_is_current(lease, now=current_time)

    def heartbeat() -> None:
        wait_seconds = max(0.25, float(lease_ttl_seconds) / 3)
        while not stop_heartbeat.wait(wait_seconds):
            current_time = float(now())
            if not store.renew_operator_lease(
                lease, ttl_seconds=lease_ttl_seconds, now=current_time,
            ):
                lost_lease.set()
                return

    heartbeat_thread = threading.Thread(
        target=heartbeat, name="agent-schedule-lease", daemon=True,
    )
    heartbeat_thread.start()

    def consume_quota(provider: str, units: int, max_units: int) -> dict:
        if type(units) is not int or units < 0:
            raise ValueError("provider quota units are invalid")
        current_time = float(now())
        window_id = str(int(current_time // quota_window_seconds))
        usage = store.consume_provider_quota(
            provider, window_id, units, max_units, now=current_time,
        )
        if not usage["allowed"]:
            raise OperatorQuotaExhausted("provider_quota_exhausted")
        return usage

    status, reason = "completed", None
    summary = _wake_summary(None)
    try:
        if not lease_is_current():
            status, reason = "lease_lost", "lease_lost"
        else:
            value = invoke(
                mandate=mandate, lease=lease, lease_check=lease_is_current,
                deadline_monotonic=deadline, consume_provider_quota=consume_quota,
            )
            summary = _wake_summary(value)
            if lost_lease.is_set() or not lease_is_current():
                status, reason = "lease_lost", "lease_lost"
    except OperatorQuotaExhausted:
        status, reason = "schedule_paused", "provider_quota_exhausted"
    except Exception as exc:
        code = getattr(exc, "schedule_reason", None)
        if code == "mandate_budget_exhausted":
            status, reason = "schedule_paused", "mandate_budget_exhausted"
        elif "quota" in type(exc).__name__.lower():
            status, reason = "schedule_paused", "provider_quota_exhausted"
        else:
            status, reason = "failed", "client_failure"
    finally:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=max(1.0, float(lease_ttl_seconds) / 2))

    ended_at = max(started_at, float(now()))
    if status == "completed":
        store.record_operator_wake_success(scope_id, now=ended_at)
    elif status in {"failed", "schedule_paused"}:
        failure_reason = reason or "client_failure"
        current_state = store.operator_schedule_state(scope_id)
        if (status == "failed"
                and current_state["consecutive_failures"] + 1 >= pause_after_failures):
            failure_reason = "repeated_tool_failures"
        state = store.record_operator_wake_failure(
            scope_id, failure_reason, pause_after=pause_after_failures,
            force_pause=status == "schedule_paused", now=ended_at,
        )
        if state["paused"]:
            status, reason = "schedule_paused", state["pause_reason"]

    store.record_operator_wake_run({
        "run_id": run_id, "scope_id": scope_id, "mandate_id": mandate.mandate_id,
        "fencing_token": lease["fencing_token"], "started_at": started_at,
        "ended_at": ended_at, "status": status, "summary": summary,
    })
    audit.append("agent_schedule_wake_finished", {
        "run_id": run_id, "mandate_id": mandate.mandate_id,
        "fencing_token": lease["fencing_token"], "status": status,
        "reason": reason, "summary": summary,
    })
    store.release_operator_lease(lease)
    return result(status, reason, summary)


def run_universe_parallel(tickers: list[str], make_run_one: Callable[[], Callable], workers: int,
                          market_open: Callable[[], bool] | None, audit: AuditLog,
                          governor=None) -> RunSummary:
    """Like ``run_universe`` with up to ``workers`` tickers at once.

    ``make_run_one()`` is called once per worker thread: a graph keeps per-run
    state, so threads never share one. Results come back in universe order.
    """
    summary = RunSummary()
    if market_open is not None and not market_open():
        summary.skipped_reason = "market_closed"
        audit.append("run_skipped", {"reason": "market_closed", "tickers": tickers})
        return summary
    local = threading.local()

    def one(ticker):
        if governor is not None and (reason := governor.enter(ticker)):
            return ("skipped", reason)
        try:
            if not hasattr(local, "run_one"):
                local.run_one = make_run_one()
            return local.run_one(ticker)
        finally:
            if governor is not None:
                governor.leave()

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ticker") as pool:
        futures = {pool.submit(one, ticker): (i, ticker) for i, ticker in enumerate(tickers)}
        done = []
        for future in as_completed(futures):
            i, ticker = futures[future]
            try:
                done.append((i, ticker, future.result(), None))
            except Exception as exc:  # one ticker's failure must not cost the rest of the run
                done.append((i, ticker, None, str(exc) or type(exc).__name__))
    for _i, ticker, outcome, message in sorted(done, key=lambda d: d[0]):
        if message is None and isinstance(outcome, tuple) and outcome[:1] == ("skipped",):
            _skip(summary, audit, ticker, outcome[1])
        elif message is None:
            summary.results.append((ticker, outcome))
        else:
            logger.warning("scheduled run failed for %s: %s", ticker, message)
            audit.append("ticker_error", {"ticker": ticker, "error": message})
            summary.errors.append((ticker, message))
    return summary
