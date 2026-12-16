"""Deterministic account watch passes; this module never constructs an LLM graph."""

from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Literal

from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.market_data import MarketDataSnapshot
from tradingagents.execution.models import BrokerSnapshot, IntentState, OrderIntent, OrderSide
from tradingagents.execution.reanalysis import scan_gap_events, scan_sec_filings
from tradingagents.execution.session_clock import session_date
from tradingagents.execution.store import ExecutionStore

_EQUITY_SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
_WATCH_NOTIFICATION_CLAIM_TTL = 60.0
_WATCH_NOTIFICATION_HEARTBEAT = 15.0


@dataclass(frozen=True)
class WatchPassResult:
    status: Literal["disabled", "idle", "ok", "blocked", "failure", "skipped"]
    reason: str | None = None
    account_key: str | None = None
    mode: str | None = None


class _WatchObservationError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _WatchTimeoutError(TimeoutError):
    """A bounded broker read exceeded its watch-pass budget."""


def _finite(name: str, value) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        raise _WatchObservationError(f"invalid_{name}")
    return float(value)


def _mode_for(broker, snapshot: BrokerSnapshot | None = None) -> str:
    mode = getattr(broker, "mode", None)
    if mode not in {"paper", "live"} and isinstance(getattr(broker, "paper", None), bool):
        mode = "paper" if broker.paper else "live"
    if mode not in {"paper", "live"} and snapshot is not None:
        mode = snapshot.account_mode
    if mode not in {"paper", "live"}:
        raise _WatchObservationError("invalid_account_mode")
    return mode


def _scope_key(broker, snapshot: BrokerSnapshot | None, mode: str) -> str:
    candidate = getattr(broker, "watch_scope_key", None)
    if not isinstance(candidate, str) or not candidate.strip():
        candidate = snapshot.account_key if snapshot is not None else getattr(broker, "account_key", None)
    if not isinstance(candidate, str) or not candidate.strip():
        candidate = f"unresolved:{mode}"
    return candidate.strip()


def _snapshot_lock(broker):
    lock = getattr(broker, "_watch_snapshot_in_flight", None)
    if lock is None:
        lock = threading.Lock()
        broker._watch_snapshot_in_flight = lock
    return lock


def _read_snapshot(broker, timeout_seconds: float) -> BrokerSnapshot:
    deadline = getattr(broker, "confirmation_deadline", None)
    remote_capable = (not getattr(broker, "_injected_client", False)
                      or getattr(broker, "_transport_factory", None) is not None)
    try:
        if callable(deadline) and remote_capable:
            with deadline(timeout_seconds):
                return broker.snapshot()
        return bounded_read(broker.snapshot, timeout_seconds, _snapshot_lock(broker))
    except TimeoutError as exc:
        raise _WatchTimeoutError from exc


def _validate_snapshot(snapshot: BrokerSnapshot, broker, now: float,
                       max_age_seconds: float) -> None:
    if not isinstance(snapshot, BrokerSnapshot):
        raise _WatchObservationError("invalid_broker_snapshot")
    expected_mode = _mode_for(broker, snapshot)
    if snapshot.account_mode != expected_mode:
        raise _WatchObservationError("account_mode_mismatch")
    if not isinstance(snapshot.account_key, str) or not snapshot.account_key.strip():
        raise _WatchObservationError("account_identity_missing")
    if type(snapshot.market_open) is not bool:
        raise _WatchObservationError("invalid_market_state")
    for name in ("cash", "equity", "day_pl"):
        _finite(name, getattr(snapshot, name))
    if snapshot.observed_at is None:
        raise _WatchObservationError("broker_snapshot_time_missing")
    observed_at = _finite("broker_snapshot_time", snapshot.observed_at)
    age = now - observed_at
    if age < 0:
        raise _WatchObservationError("future_broker_snapshot")
    if age > max_age_seconds:
        raise _WatchObservationError("stale_broker_snapshot")
    if not isinstance(snapshot.positions, dict):
        raise _WatchObservationError("invalid_positions")
    for ticker, quantity in snapshot.positions.items():
        if not isinstance(ticker, str) or not ticker.strip() or ticker != ticker.strip().upper():
            raise _WatchObservationError("invalid_position_symbol")
        _finite("position_quantity", quantity)


def _session_date(now: float, timezone_name: str = "America/New_York") -> str:
    try:
        return session_date(now, timezone_name)
    except (OverflowError, OSError, ValueError) as exc:
        raise _WatchObservationError("invalid_watch_time") from exc


def _notify(notify, text: str, audit, account_key: str, mode: str, now: float) -> bool:
    if notify is None:
        return False
    try:
        notify(text)
        return True
    except Exception:
        audit.append("watch_notification_failed", {
            "account_key": account_key, "mode": mode, "observed_at": now,
            "reason": "notifier_error",
        })
        return False


def _failure(config: ExecutionConfig, store: ExecutionStore, audit, broker,
             reason: str, now: float, snapshot: BrokerSnapshot | None = None,
             notify=None) -> WatchPassResult:
    policy = config.watch
    mode = snapshot.account_mode if snapshot is not None else None
    try:
        mode = _mode_for(broker, snapshot)
    except _WatchObservationError:
        mode = mode if mode in {"paper", "live"} else "paper"
    account_scope = _scope_key(broker, snapshot, mode)
    account_key = snapshot.account_key if snapshot is not None else getattr(broker, "account_key", None)
    count = store.record_watch_failure(account_scope, mode, now, reason)
    audit.append("watch_failure", {
        "account_key": account_key, "account_scope": account_scope,
        "mode": mode, "reason": reason,
        "consecutive_failures": count,
        "notification_threshold": policy.failure_notification_threshold,
        "observed_at": now,
    })
    if (notify is not None and count >= policy.failure_notification_threshold
            and store.mark_watch_failures_notified(account_scope, mode,
                                                   policy.failure_notification_threshold)):
        delivered = _notify(notify, "Execution watch has repeated data or broker failures.",
                            audit, account_key or account_scope, mode, now)
        if delivered:
            audit.append("watch_failure_notified", {
                "account_key": account_key, "account_scope": account_scope, "mode": mode,
                "consecutive_failures": count, "observed_at": now,
            })
        else:
            store.reset_watch_failures_notified(account_scope, mode,
                                                policy.failure_notification_threshold)
    return WatchPassResult("failure", reason, account_key or account_scope, mode)


def _record_watch_success(store, audit, account_key: str, account_scope: str, mode: str,
                          session_date: str, snapshot: BrokerSnapshot, at: float,
                          previous_state: dict | None) -> None:
    store.record_watch_pass(account_scope, mode, session_date, at,
                            max(0.0, at - snapshot.observed_at))
    if previous_state and previous_state["consecutive_failures"]:
        audit.append("watch_recovered", {
            "account_key": account_key, "account_scope": account_scope,
            "mode": mode, "session_date": session_date,
            "previous_failures": previous_state["consecutive_failures"],
            "observed_at": at,
        })


def _market_lock(provider):
    lock = getattr(provider, "_watch_request_in_flight", None)
    if lock is None:
        lock = threading.Lock()
        provider._watch_request_in_flight = lock
    return lock


def _fetch_market_data(provider, symbols: list[str], policy, include_vix: bool,
                       fixed_now: float | None) -> MarketDataSnapshot:
    if provider is None:
        raise _WatchObservationError("market_data_not_configured")
    try:
        result = bounded_read(
            lambda: provider.fetch(
                symbols, max_quote_age_seconds=policy.max_quote_age_seconds,
                provider_timeout_seconds=policy.provider_timeout_seconds,
                include_vix=include_vix, now=fixed_now),
            policy.provider_timeout_seconds, _market_lock(provider),
        )
    except TimeoutError as exc:
        raise _WatchTimeoutError from exc
    except Exception as exc:
        error_name = type(exc).__name__.lower()
        reason = ("stale_market_data" if "stale" in error_name else
                  "market_data_timeout" if "timeout" in error_name else "market_data_failed")
        raise _WatchObservationError(reason) from exc
    if not isinstance(result, MarketDataSnapshot):
        raise _WatchObservationError("invalid_market_data_snapshot")
    return result


def _watch_action_id(account_key: str, mode: str, session_date: str,
                     ticker: str, action_type: str) -> str:
    identity = "|".join((account_key, mode, session_date, ticker, action_type))
    return "watch-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _position_notification(action: dict) -> str:
    body = action["body"]
    if action["action_type"] == "close":
        return body["notification_message"]
    if body.get("kind") == "daily_loss":
        return (f"Daily loss limit reached in session {action['session_date']}: day P&L "
                f"{body['day_pl']:.2f} was at or below the {body['threshold']:.2f} limit; "
                "check the current kill-switch status.")
    verb = (f"blocked new buys in session {action['session_date']}"
            if action["action_type"] == "block" else "crossed the loss limit")
    return (f"Execution watch: {action['ticker']} {verb}; loss {body['loss_pct']:.2f}% "
            f"at bid {body['bid']:.4f} against entry {body['average_entry_price']:.4f}.")


def _reserve_daily_loss_notification(store, account_key: str, mode: str,
                                     session_date: str, day_pl: float,
                                     threshold: float) -> None:
    ticker = "__ACCOUNT__"
    action_id = _watch_action_id(account_key, mode, session_date, ticker, "notify")
    store.reserve_watch_action(
        account_key, mode, session_date, ticker, "notify", action_id,
        {"kind": "daily_loss", "day_pl": day_pl, "threshold": threshold},
    )


def _close_intent(account_key: str, mode: str, session_date: str,
                  ticker: str, quantity: int, bid: float,
                  instrument: InstrumentIdentity | dict | None = None) -> OrderIntent:
    identity = InstrumentIdentity.model_validate(instrument) if instrument is not None else None
    if mode == "live" and identity is None:
        raise ValueError("watch_close_instrument_identity_missing")
    digest = hashlib.sha256(
        f"{account_key}|{mode}|{session_date}|{ticker}|close".encode()
    ).hexdigest()
    return OrderIntent(
        intent_id=f"watch-{digest[:32]}", client_order_id=f"ta-watch-{digest[:32]}",
        run_id=f"watch-{session_date}", ticker=ticker, trade_date=session_date,
        instrument_isin=identity.isin if identity else None,
        exchange_id=identity.exchange_id if identity else None,
        instrument_currency=identity.currency if identity else None,
        execution_date=session_date, side=OrderSide.SELL, qty=quantity,
        limit_price=bid, reference_price=bid, rating="Position loss limit",
        sizing_source="watch_full_position", mode=mode,
    )


def _dispatch_close_action(action_id: str, details: dict, config, broker, store,
                           audit, notify, approval, live_enabled: bool,
                           account_key: str, mode: str, session_date: str,
                           observed_at: float) -> str:
    from tradingagents.execution.runner import _submit_prepared_intent_locked

    ticker, quantity, bid = details["ticker"], details["quantity"], details["bid"]
    try:
        intent = _close_intent(
            account_key, mode, session_date, ticker, quantity, bid,
            instrument=details.get("position_instrument"),
        )
    except ValueError as exc:
        reason = str(exc)
        audit.append("watch_close_refused", {"reason": reason, **details},
                     intent_id=f"watch-{action_id}")
        store.update_watch_action(action_id, "reserved", "rejected",
                                  details={"outcome": "rejected", "reason": reason})
        return "rejected"
    audit.append("watch_close_started", {**details, "intent_id": intent.intent_id},
                 intent_id=intent.intent_id)

    approval_messages: list[str] = []

    def approval_notify(pending_intent, reason, symbol=ticker, shares=quantity):
        approval_messages.append(
            f"Execution watch close for {symbol} was queued for approval ({reason}) "
            f"in session {session_date}; full position: {shares} shares."
        )

    deadline = getattr(broker, "confirmation_deadline", None)
    budget = deadline(config.watch.provider_timeout_seconds) if callable(deadline) else nullcontext()
    outcome = None
    recovered_intent = None
    try:
        with budget:
            outcome = _submit_prepared_intent_locked(
                intent, config, broker, store, audit,
                approval=approval, notify=approval_notify,
                now=lambda: observed_at, live_enabled=live_enabled,
            )
    except Exception as exc:
        recovered_intent = store.get_intent(intent.intent_id)
        if recovered_intent is not None and recovered_intent.state in {
                IntentState.PENDING_APPROVAL, IntentState.APPROVED}:
            status, event_type = "pending_approval", "watch_close_queued_recovered"
            reason = recovered_intent.approval_reason or "approval_pending"
            audit.append(event_type, {
                "reason": reason, "recovered_after_error": type(exc).__name__, **details,
            }, intent_id=recovered_intent.intent_id)
        elif recovered_intent is not None and recovered_intent.state == IntentState.SUBMITTED:
            status, event_type = "submitted", "watch_close_submitted_recovered"
            reason = recovered_intent.reason or "persisted_submission"
            audit.append(event_type, {
                "reason": reason, "recovered_after_error": type(exc).__name__, **details,
            }, intent_id=recovered_intent.intent_id)
        elif recovered_intent is not None and recovered_intent.state == IntentState.UNKNOWN:
            status, event_type = "unknown", "watch_close_unknown_recovered"
            reason = recovered_intent.reason or "persisted_unknown_result"
            audit.append(event_type, {
                "reason": reason, "recovered_after_error": type(exc).__name__, **details,
            }, intent_id=recovered_intent.intent_id)
        else:
            status, reason, event_type = "failed", "close_dispatch_failed", "watch_close_failed"
            audit.append(event_type, {
                "reason": reason, "error_type": type(exc).__name__, **details,
            }, intent_id=intent.intent_id)
    else:
        state, reason = outcome.state, outcome.reason
        if state == IntentState.SUBMITTED:
            status, event_type = "submitted", "watch_close_submitted"
        elif state in {IntentState.PENDING_APPROVAL, IntentState.APPROVED}:
            status, event_type = "pending_approval", "watch_close_queued"
        elif state == IntentState.UNKNOWN:
            status, event_type = "unknown", "watch_close_failed"
        elif state == IntentState.FAILED:
            status, event_type = "failed", "watch_close_failed"
        else:
            status, event_type = "rejected", "watch_close_refused"
        audit.append(event_type, {
            "reason": reason, "state": state.value if state else None, **details,
        }, intent_id=outcome.intent.intent_id if outcome.intent else intent.intent_id)
    update_details = {"outcome": status, "reason": reason}
    if status == "pending_approval":
        pending_intent = outcome.intent if outcome is not None else recovered_intent
        if pending_intent is None or pending_intent.state != IntentState.PENDING_APPROVAL:
            pending_intent = store.get_intent(intent.intent_id)
        approval_reason = (pending_intent.approval_reason if pending_intent is not None else None)
        if not approval_reason and reason != "already_pending":
            approval_reason = reason
        message = (approval_messages[-1] if approval_messages else
                   f"Execution watch close for {ticker} was queued for approval "
                   f"({approval_reason or 'human_approval'}) in session {session_date}; "
                   f"full position: {quantity} shares.")
        update_details.update({"notification_status": "reserved",
                               "notification_message": message})
    store.update_watch_action(action_id, "reserved", status, intent_id=intent.intent_id,
                              details=update_details)
    return status


def _notify_pending_position_actions(store, audit, account_key: str, mode: str,
                                     session_date: str, notify, now: float) -> None:
    if notify is None:
        return
    delivery_started_monotonic = time.monotonic()
    for pending in store.pending_watch_notifications(account_key, mode, session_date):
        action_now = now + (time.monotonic() - delivery_started_monotonic)
        action = store.claim_watch_notification(
            pending["action_id"], action_now,
            recovery_after_seconds=_WATCH_NOTIFICATION_CLAIM_TTL,
        )
        if action is None:
            continue
        claim_id = action["body"]["notification_claim_id"]
        if action["action_type"] == "close":
            intent = store.get_intent(action["intent_id"])
            if intent is None or intent.state != IntentState.PENDING_APPROVAL:
                store.finish_watch_notification(
                    action["action_id"], claim_id,
                    delivered=None, now=now,
                )
                continue
        heartbeat_stop = threading.Event()
        started_monotonic = time.monotonic()

        def renew_claim(action_id=action["action_id"], claim=claim_id, base_now=action_now,
                        started=started_monotonic, stop=heartbeat_stop):
            while not stop.wait(_WATCH_NOTIFICATION_HEARTBEAT):
                elapsed = time.monotonic() - started
                try:
                    if not store.renew_watch_notification(action_id, claim, base_now + elapsed):
                        return
                except Exception:
                    return

        heartbeat = threading.Thread(target=renew_claim, name="watch-notification-lease", daemon=True)
        heartbeat.start()
        try:
            delivered = _notify(notify, _position_notification(action), audit,
                                account_key, mode, action_now)
        finally:
            heartbeat_stop.set()
        heartbeat.join(timeout=2.0)
        elapsed = time.monotonic() - started_monotonic
        store.finish_watch_notification(
            action["action_id"], claim_id, delivered=delivered, now=action_now + elapsed,
        )


def _position_skip(audit, account_key: str, mode: str, session_date: str,
                   ticker: str, reason: str, now: float, **values) -> None:
    audit.append("watch_position_skipped", {
        "account_key": account_key, "mode": mode, "session_date": session_date,
        "ticker": ticker, "reason": reason, "observed_at": now, **values,
    })


def _market_skip(audit, account_key: str, mode: str, session_date: str,
                 condition: str, reason: str, now: float, **values) -> None:
    audit.append("watch_skipped", {
        "account_key": account_key, "mode": mode, "session_date": session_date,
        "condition": condition, "reason": reason, "observed_at": now, **values,
    })


def _market_error_reason(kind: str, error: str | None) -> str:
    suffix = {
        "missing": "quote_missing", "stale": "stale_market_quote",
        "future": "future_market_quote", "invalid": "invalid_market_quote",
        "unavailable": "quote_unavailable", "timeout": "quote_timeout",
        "previous_close_missing": "previous_close_missing",
    }.get(error, "quote_missing")
    return f"{kind}_{suffix}"


def _position_error_reason(error: str | None) -> str:
    return {
        "missing": "quote_missing", "stale": "stale_quote", "future": "future_quote",
        "invalid": "invalid_quote", "unavailable": "quote_unavailable",
        "timeout": "quote_timeout", "previous_close_missing": "quote_missing",
    }.get(error, "quote_missing")


def _evaluate_market_conditions(policy, market_snapshot: MarketDataSnapshot,
                                store: ExecutionStore, audit, account_key: str,
                                mode: str, session_date: str, now: float) -> bool:
    blocked = False
    if policy.spy_drop_pct is not None:
        mark = market_snapshot.quotes.get("SPY")
        if mark is None:
            _market_skip(audit, account_key, mode, session_date, "market:spy_drop",
                         _market_error_reason("spy", market_snapshot.errors.get("SPY")), now)
        else:
            age = now - mark.observed_at
            if age < 0:
                _market_skip(audit, account_key, mode, session_date, "market:spy_drop",
                             "future_market_quote", now, quote_at=mark.observed_at)
            elif age > policy.max_quote_age_seconds:
                _market_skip(audit, account_key, mode, session_date, "market:spy_drop",
                             "stale_market_quote", now, quote_at=mark.observed_at,
                             quote_age_seconds=age)
            elif mark.previous_close is None:
                _market_skip(audit, account_key, mode, session_date, "market:spy_drop",
                             "spy_previous_close_missing", now, bid=mark.bid)
            else:
                drop_pct = (mark.bid / mark.previous_close - 1) * 100
                active = mark.bid / mark.previous_close < 1 - policy.spy_drop_pct / 100
                changed = store.set_watch_condition(
                    account_key, mode, "market:spy_drop", active, now,
                    threshold=policy.spy_drop_pct, value=drop_pct,
                    reason="SPY fell through configured drop threshold" if active
                    else "SPY drop threshold cleared",
                )
                blocked = blocked or active
                if changed:
                    audit.append("watch_market_condition", {
                        "account_key": account_key, "mode": mode,
                        "session_date": session_date, "condition": "market:spy_drop",
                        "active": active, "threshold": policy.spy_drop_pct,
                        "value": drop_pct, "bid": mark.bid,
                        "previous_close": mark.previous_close,
                        "quote_at": mark.observed_at, "observed_at": now,
                    })
    if policy.vix_high is not None:
        mark = market_snapshot.vix
        if mark is None:
            _market_skip(audit, account_key, mode, session_date, "market:vix_high",
                         _market_error_reason("vix", market_snapshot.errors.get("^VIX")), now)
        else:
            age = now - mark.observed_at
            if age < 0:
                _market_skip(audit, account_key, mode, session_date, "market:vix_high",
                             "future_market_quote", now, quote_at=mark.observed_at)
            elif age > policy.max_quote_age_seconds:
                _market_skip(audit, account_key, mode, session_date, "market:vix_high",
                             "stale_market_quote", now, quote_at=mark.observed_at,
                             quote_age_seconds=age)
            else:
                active = mark.value > policy.vix_high
                changed = store.set_watch_condition(
                    account_key, mode, "market:vix_high", active, now,
                    threshold=policy.vix_high, value=mark.value,
                    reason="VIX reached configured high threshold" if active
                    else "VIX high threshold cleared",
                )
                blocked = blocked or active
                if changed:
                    audit.append("watch_market_condition", {
                        "account_key": account_key, "mode": mode,
                        "session_date": session_date, "condition": "market:vix_high",
                        "active": active, "threshold": policy.vix_high,
                        "value": mark.value, "quote_at": mark.observed_at,
                        "observed_at": now,
                    })
    return blocked


def run_watch_pass(config: ExecutionConfig, broker, market_data, store: ExecutionStore,
                   audit, notify=None, now: float | None = None,
                   approval=None, live_enabled: bool = False) -> WatchPassResult:
    """Run one bounded daily-loss and position pass without constructing an LLM."""
    policy = config.watch
    if policy is None or not policy.enabled:
        return WatchPassResult("disabled")
    fixed_now = None if now is None else _finite("watch_time", now)
    pass_now = time.time() if fixed_now is None else fixed_now
    pass_started_monotonic = time.monotonic()
    initial = None
    try:
        initial = _read_snapshot(broker, policy.provider_timeout_seconds)
        pass_now = time.time() if fixed_now is None else fixed_now
        _validate_snapshot(initial, broker, pass_now, policy.max_quote_age_seconds)
    except _WatchObservationError as exc:
        scoped_snapshot = initial if isinstance(initial, BrokerSnapshot) else None
        if exc.reason in {"stale_broker_snapshot", "future_broker_snapshot"}:
            mode = _mode_for(broker, scoped_snapshot)
            audit.append("watch_skipped", {
                "reason": exc.reason,
                "account_key": _scope_key(broker, scoped_snapshot, mode),
                "mode": mode, "observed_at": pass_now,
            })
        return _failure(config, store, audit, broker, exc.reason, pass_now,
                        snapshot=scoped_snapshot, notify=notify)
    except _WatchTimeoutError:
        return _failure(config, store, audit, broker, "broker_snapshot_timeout", pass_now,
                        notify=notify)
    except Exception:
        return _failure(config, store, audit, broker, "broker_snapshot_failed", pass_now,
                        notify=notify)

    mode = initial.account_mode
    account_key = initial.account_key
    account_scope = _scope_key(broker, initial, mode)
    timezone_name = getattr(broker, "session_timezone", "America/New_York")
    session_date = _session_date(pass_now, timezone_name)

    def deliver_pending_notifications():
        elapsed = time.monotonic() - pass_started_monotonic
        notification_at = time.time() if fixed_now is None else fixed_now + elapsed
        _notify_pending_position_actions(
            store, audit, account_key, mode, _session_date(notification_at, timezone_name), notify,
            notification_at,
        )

    review_policy = policy.review_event_policy
    if review_policy is not None and review_policy.enabled:
        try:
            scan_sec_filings(
                config, store, audit, account_key=account_key, mode=mode,
                positions=initial.positions,
                position_instruments=initial.position_instruments,
                now=pass_now, session_date=session_date,
            )
        except Exception as exc:
            # Event discovery is additive: a source problem must not interrupt
            # the existing protection and risk pass.
            audit.append("event_trigger_source_failed", {
                "source": "sec", "error_class": type(exc).__name__,
                "observed_at": pass_now,
            })

    if not initial.market_open:
        audit.append("watch_idle", {
            "account_key": account_key, "mode": mode, "session_date": session_date,
            "reason": "market_closed", "observed_at": pass_now,
        })
        deliver_pending_notifications()
        return WatchPassResult("idle", "market_closed", account_key, mode)

    before = store.watch_state(account_scope, mode)
    daily_loss_threshold = -config.limits.allocated_capital * config.limits.max_daily_loss_pct / 100
    transition = False
    locked_snapshot = initial
    try:
        with store.execution_lock(timeout=min(policy.provider_timeout_seconds,
                                               policy.interval_seconds)):
            locked_snapshot = _read_snapshot(broker, policy.provider_timeout_seconds)
            checked_at = time.time() if fixed_now is None else fixed_now
            _validate_snapshot(locked_snapshot, broker, checked_at,
                               policy.max_quote_age_seconds)
            if (locked_snapshot.account_key != initial.account_key
                    or locked_snapshot.account_mode != initial.account_mode):
                raise _WatchObservationError("account_changed_during_watch")
            pass_now = checked_at
            session_date = _session_date(checked_at, timezone_name)
            if not locked_snapshot.market_open:
                audit.append("watch_idle", {
                    "account_key": account_key, "mode": mode, "session_date": session_date,
                    "reason": "market_closed", "observed_at": checked_at,
                })
                return WatchPassResult("idle", "market_closed", account_key, mode)
            if locked_snapshot.day_pl <= daily_loss_threshold:
                switch = store.kill_switch()
                transition = not switch.active
                if transition:
                    store.activate_kill_switch("daily loss limit reached", activated_by="daily_loss")
                _reserve_daily_loss_notification(store, account_key, mode, session_date,
                                                 locked_snapshot.day_pl, daily_loss_threshold)
    except _WatchTimeoutError:
        return _failure(config, store, audit, broker, "broker_snapshot_timeout", pass_now,
                        snapshot=initial, notify=notify)
    except TimeoutError:
        audit.append("watch_skipped", {
            "account_key": account_key, "mode": mode, "session_date": session_date,
            "reason": "execution_lock_busy", "observed_at": pass_now,
        })
        return WatchPassResult("skipped", "execution_lock_busy", account_key, mode)
    except _WatchObservationError as exc:
        if exc.reason in {"stale_broker_snapshot", "future_broker_snapshot"}:
            audit.append("watch_skipped", {
                "account_key": account_key, "mode": mode, "session_date": session_date,
                "reason": exc.reason, "observed_at": pass_now,
            })
        return _failure(config, store, audit, broker, exc.reason, pass_now,
                        snapshot=initial, notify=notify)
    except Exception:
        return _failure(config, store, audit, broker, "broker_snapshot_failed", pass_now,
                        snapshot=initial, notify=notify)

    if locked_snapshot.day_pl <= daily_loss_threshold:
        _record_watch_success(store, audit, account_key, account_scope, mode,
                              session_date, locked_snapshot, pass_now, before)
        audit.append("watch_daily_loss_triggered", {
            "account_key": account_key, "account_scope": account_scope,
            "mode": mode, "session_date": session_date,
            "day_pl": locked_snapshot.day_pl, "threshold": daily_loss_threshold,
            "transition": transition, "observed_at": pass_now,
        })
        deliver_pending_notifications()
        return WatchPassResult("blocked", "daily_loss_limit", account_key, mode)

    audit.append("watch_pass", {
        "account_key": account_key, "account_scope": account_scope,
        "mode": mode, "session_date": session_date,
        "day_pl": locked_snapshot.day_pl, "threshold": daily_loss_threshold,
        "observed_at": pass_now,
    })
    pending_closes = store.pending_watch_closes(account_key, mode, session_date)
    symbols = {ticker for ticker, qty in locked_snapshot.positions.items()
               if qty and _EQUITY_SYMBOL.fullmatch(ticker)}
    symbols.update(action["ticker"] for action in pending_closes
                   if _EQUITY_SYMBOL.fullmatch(action["ticker"]))
    if policy.spy_drop_pct is not None:
        symbols.add("SPY")
    include_vix = policy.vix_high is not None
    has_watch_data = bool(symbols or include_vix)
    if not has_watch_data:
        deliver_pending_notifications()
        _record_watch_success(store, audit, account_key, account_scope, mode,
                              session_date, locked_snapshot, pass_now, before)
        return WatchPassResult("ok", account_key=account_key, mode=mode)

    try:
        market_snapshot = _fetch_market_data(
            market_data, sorted(symbols), policy, include_vix,
            pass_now if fixed_now is not None else None,
        )
    except _WatchObservationError as exc:
        audit.append("watch_skipped", {
            "account_key": account_key, "mode": mode, "session_date": session_date,
            "reason": exc.reason, "observed_at": pass_now,
        })
        return _failure(config, store, audit, broker, exc.reason, pass_now,
                        snapshot=locked_snapshot, notify=notify)
    except _WatchTimeoutError:
        audit.append("watch_skipped", {
            "account_key": account_key, "mode": mode, "session_date": session_date,
            "reason": "market_data_timeout", "observed_at": pass_now,
        })
        return _failure(config, store, audit, broker, "market_data_timeout", pass_now,
                        snapshot=locked_snapshot, notify=notify)

    # Price data is fetched outside the shared lock. Re-read the account before
    # acting so a concurrent daily run cannot make this mark refer to old size.
    triggered = False
    market_triggered = False
    daily_transition_after_quotes = False
    final_snapshot = locked_snapshot
    try:
        with store.execution_lock(timeout=min(policy.provider_timeout_seconds,
                                               policy.interval_seconds)):
            final_snapshot = _read_snapshot(broker, policy.provider_timeout_seconds)
            checked_at = time.time() if fixed_now is None else pass_now
            _validate_snapshot(final_snapshot, broker, checked_at,
                               policy.max_quote_age_seconds)
            if (final_snapshot.account_key != account_key
                    or final_snapshot.account_mode != mode):
                raise _WatchObservationError("account_changed_during_watch")
            pass_now = checked_at
            session_date = _session_date(checked_at, timezone_name)
            if not final_snapshot.market_open:
                audit.append("watch_idle", {
                    "account_key": account_key, "mode": mode, "session_date": session_date,
                    "reason": "market_closed", "observed_at": checked_at,
                })
                return WatchPassResult("idle", "market_closed", account_key, mode)
            if final_snapshot.day_pl <= daily_loss_threshold:
                switch = store.kill_switch()
                daily_transition_after_quotes = not switch.active
                if daily_transition_after_quotes:
                    store.activate_kill_switch("daily loss limit reached", activated_by="daily_loss")
                _reserve_daily_loss_notification(store, account_key, mode, session_date,
                                                 final_snapshot.day_pl, daily_loss_threshold)
            if final_snapshot.day_pl > daily_loss_threshold:
                market_triggered = _evaluate_market_conditions(
                    policy, market_snapshot, store, audit, account_key,
                    mode, session_date, checked_at,
                )
                for ticker, quantity in final_snapshot.positions.items():
                    if quantity == 0:
                        continue
                    if quantity < 0:
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "short_position", checked_at, quantity=quantity)
                        continue
                    if not quantity.is_integer():
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "fractional_position", checked_at, quantity=quantity)
                        continue
                    basis_map = final_snapshot.position_avg_prices or {}
                    basis = basis_map.get(ticker)
                    if (isinstance(basis, bool) or not isinstance(basis, (int, float))
                            or not math.isfinite(basis) or basis <= 0):
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "average_entry_missing", checked_at, quantity=quantity)
                        continue
                    mark = market_snapshot.quotes.get(ticker)
                    if mark is None:
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       _position_error_reason(
                                           market_snapshot.errors.get(ticker)),
                                       checked_at, quantity=quantity)
                        continue
                    age = checked_at - mark.observed_at
                    if age < 0:
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "future_quote", checked_at, quote_at=mark.observed_at)
                        continue
                    if age > policy.max_quote_age_seconds:
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "stale_quote", checked_at, quote_at=mark.observed_at,
                                       quote_age_seconds=age)
                        continue
                    loss_pct = (mark.bid / basis - 1) * 100
                    if loss_pct > -policy.max_loss_per_position_pct:
                        continue
                    triggered = True
                    details = {
                        "ticker": ticker, "quantity": int(quantity), "bid": mark.bid,
                        "position_instrument": (final_snapshot.position_instruments or {}).get(ticker),
                        "average_entry_price": float(basis), "loss_pct": loss_pct,
                        "threshold_pct": policy.max_loss_per_position_pct,
                        "quote_at": mark.observed_at, "quote_age_seconds": age,
                    }
                    audit.append("watch_position_triggered", {
                        "account_key": account_key, "mode": mode,
                        "session_date": session_date, "observed_at": checked_at, **details,
                    })
                    action_type = policy.position_action
                    if action_type == "block":
                        store.set_watch_condition(
                            account_key, mode, f"ticker_loss:{ticker}", True, checked_at,
                            session_date=session_date,
                            threshold=policy.max_loss_per_position_pct, value=loss_pct,
                            reason="position loss threshold reached",
                        )
                    action_id = _watch_action_id(account_key, mode, session_date,
                                                 ticker, action_type)
                    is_new = store.reserve_watch_action(
                        account_key, mode, session_date, ticker, action_type,
                        action_id, details,
                    )
                    action = store.watch_action_for(account_key, mode, session_date,
                                                    ticker, action_type)
                    if action_type in {"block", "notify"}:
                        if is_new:
                            audit.append("watch_position_action", {
                                "action": action_type, "status": "reserved", **details,
                            })
                        continue
                    if action_type != "close" or action is None or action["status"] != "reserved":
                        continue
                    _dispatch_close_action(
                        action_id, details, config, broker, store, audit, notify,
                        approval, live_enabled, account_key, mode,
                        session_date, checked_at,
                    )
                # Resume a durable close reservation after restart even when the
                # fresh quote has recovered above the trigger threshold.
                for pending in store.pending_watch_closes(account_key, mode, session_date):
                    ticker = pending["ticker"]
                    quantity = final_snapshot.positions.get(ticker, 0.0)
                    if quantity <= 0 or not quantity.is_integer():
                        reason = "position_missing" if quantity <= 0 else "fractional_position"
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       reason, checked_at, quantity=quantity)
                        store.update_watch_action(
                            pending["action_id"], "reserved", "rejected",
                            details={"outcome": "rejected", "reason": reason},
                        )
                        continue
                    mark = market_snapshot.quotes.get(ticker)
                    if mark is None:
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       _position_error_reason(
                                           market_snapshot.errors.get(ticker)),
                                       checked_at, quantity=quantity)
                        continue
                    age = checked_at - mark.observed_at
                    if age < 0 or age > policy.max_quote_age_seconds:
                        reason = "future_quote" if age < 0 else "stale_quote"
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       reason, checked_at, quote_at=mark.observed_at,
                                       quote_age_seconds=age)
                        continue
                    basis = (final_snapshot.position_avg_prices or {}).get(ticker)
                    if (isinstance(basis, bool) or not isinstance(basis, (int, float))
                            or not math.isfinite(basis) or basis <= 0):
                        _position_skip(audit, account_key, mode, session_date, ticker,
                                       "average_entry_missing", checked_at, quantity=quantity)
                        continue
                    details = {
                        "ticker": ticker, "quantity": int(quantity), "bid": mark.bid,
                        "position_instrument": (final_snapshot.position_instruments or {}).get(ticker),
                        "average_entry_price": float(basis),
                        "loss_pct": (mark.bid / basis - 1) * 100,
                        "threshold_pct": policy.max_loss_per_position_pct,
                        "quote_at": mark.observed_at, "quote_age_seconds": age,
                    }
                    triggered = True
                    store.update_watch_action(pending["action_id"], "reserved", "reserved",
                                              details=details)
                    _dispatch_close_action(
                        pending["action_id"], details, config, broker, store, audit,
                        notify, approval, live_enabled, account_key, mode,
                        session_date, checked_at,
                    )
                if not market_snapshot.errors:
                    _record_watch_success(store, audit, account_key, account_scope, mode,
                                          session_date, final_snapshot, checked_at, before)
    except _WatchTimeoutError:
        return _failure(config, store, audit, broker, "broker_snapshot_timeout", pass_now,
                        snapshot=locked_snapshot, notify=notify)
    except TimeoutError:
        audit.append("watch_skipped", {
            "account_key": account_key, "mode": mode, "session_date": session_date,
            "reason": "execution_lock_busy", "observed_at": pass_now,
        })
        return WatchPassResult("skipped", "execution_lock_busy", account_key, mode)
    except _WatchObservationError as exc:
        return _failure(config, store, audit, broker, exc.reason, pass_now,
                        snapshot=locked_snapshot, notify=notify)
    except Exception:
        return _failure(config, store, audit, broker, "position_watch_failed", pass_now,
                        snapshot=locked_snapshot, notify=notify)
    finally:
        try:
            deliver_pending_notifications()
        except Exception:
            audit.append("watch_notification_failed", {
                "account_key": account_key, "mode": mode,
                "reason": "notification_state_unavailable", "observed_at": pass_now,
            })

    if review_policy is not None and review_policy.enabled and final_snapshot.market_open:
        try:
            scan_gap_events(
                config, store, audit, account_key=account_key, mode=mode,
                positions=final_snapshot.positions,
                position_instruments=final_snapshot.position_instruments,
                market_snapshot=market_snapshot,
                now=pass_now, session_date=session_date,
            )
        except Exception as exc:
            audit.append("event_trigger_source_failed", {
                "source": "market", "error_class": type(exc).__name__,
                "observed_at": pass_now,
            })

    if daily_transition_after_quotes:
        _record_watch_success(store, audit, account_key, account_scope, mode,
                              session_date, final_snapshot, pass_now, before)
        audit.append("watch_daily_loss_triggered", {
            "account_key": account_key, "account_scope": account_scope,
            "mode": mode, "session_date": session_date,
            "day_pl": final_snapshot.day_pl, "threshold": daily_loss_threshold,
            "transition": True, "observed_at": pass_now,
        })
        return WatchPassResult("blocked", "daily_loss_limit", account_key, mode)
    if final_snapshot.day_pl <= daily_loss_threshold:
        _record_watch_success(store, audit, account_key, account_scope, mode,
                              session_date, final_snapshot, pass_now, before)
        return WatchPassResult("blocked", "daily_loss_limit", account_key, mode)
    if market_snapshot.errors:
        failure = _failure(config, store, audit, broker, "market_data_partial", pass_now,
                           snapshot=final_snapshot, notify=notify)
        if triggered:
            return WatchPassResult("blocked", "position_loss", account_key, mode)
        if market_triggered:
            return WatchPassResult("blocked", "market_condition", account_key, mode)
        return failure
    if triggered:
        return WatchPassResult("blocked", "position_loss", account_key, mode)
    if market_triggered:
        return WatchPassResult("blocked", "market_condition", account_key, mode)
    return WatchPassResult("ok", account_key=account_key, mode=mode)
