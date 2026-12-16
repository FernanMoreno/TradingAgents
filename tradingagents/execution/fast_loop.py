"""Bounded daemon evaluator for owner-armed mandate playbooks."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.mandate import AgentMandate, MandatePlaybook
from tradingagents.execution.store import ExecutionStore


def _quote_time(value) -> float:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = datetime.fromtimestamp(float(value), timezone.utc)
    else:
        raise ValueError("fast-loop quote timestamp is invalid")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("fast-loop quote timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).timestamp()


def _rule_key(mandate: AgentMandate, playbook: MandatePlaybook) -> str:
    body = {
        "mandate_id": mandate.mandate_id,
        "mandate_revision": mandate.revision,
        "decision_id": playbook.decision_id,
        "playbook": playbook.model_dump(mode="json"),
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class FastLoopEvaluator:
    """Coalesce quotes in memory and submit once through an injected gated path."""

    def __init__(
        self,
        *,
        store: ExecutionStore,
        audit: AuditLog,
        mandate: AgentMandate,
        action: Callable[..., dict],
        stream_healthy: Callable[[], bool] = lambda: True,
        lease_check: Callable[[], bool] = lambda: True,
        stale_seconds: float = 15,
        cadence_seconds: float = 0.1,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if not isinstance(mandate, AgentMandate):
            raise TypeError("fast loop requires a validated mandate")
        if mandate.tier == "analyze":
            raise ValueError("analyze mandates cannot arm playbooks")
        if mandate.environment not in {"live", "paper"}:
            raise ValueError("fast loop supports only live or paper mandate environments")
        if not mandate.playbook or any(not item.decision_id for item in mandate.playbook):
            raise ValueError("fast loop needs decision-linked playbooks")
        for value, label in ((stale_seconds, "stale quote"), (cadence_seconds, "cadence")):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"fast-loop {label} bound is invalid")
        if cadence_seconds > 0.1:
            raise ValueError("fast-loop cadence cannot exceed 100 milliseconds")
        if not callable(action) or not callable(stream_healthy) or not callable(lease_check):
            raise ValueError("fast-loop action and health checks must be callable")
        self.store = store
        self.audit = audit
        self.mandate = mandate
        self.action = action
        self.stream_healthy = stream_healthy
        self.lease_check = lease_check
        self.stale_seconds = float(stale_seconds)
        self.cadence_seconds = float(cadence_seconds)
        self.now = now
        self.monotonic = monotonic
        self._latest: dict[tuple[str, str], dict] = {}
        self._last_evaluated: dict[tuple[str, str], float] = {}
        self._invalidations: dict[str, dict] = {}
        self._persisted_invalidations: set[str] = set()
        self._activated: set[str] = set()
        self._inflight: set[str] = set()
        self._lock = threading.RLock()
        self._wake = asyncio.Event()
        self._closed = False
        self._action_tasks: set[asyncio.Task] = set()
        self._evaluation_latencies_ms: list[float] = []
        self._latencies_ms: list[float] = []
        self.counters = {
            "received": 0,
            "coalesced": 0,
            "evaluated": 0,
            "expired": 0,
            "invalidated": 0,
            "staged": 0,
            "refused": 0,
            "action_errors": 0,
            "lock_wait_events": 0,
        }
        self._rules = {
            (item.isin, item.exchange_id): item for item in mandate.playbook
        }
        if len(self._rules) != len(mandate.playbook):
            raise ValueError("fast-loop mandate has duplicate listing rules")

    @property
    def pending_listing_count(self) -> int:
        with self._lock:
            return len(self._latest)

    def on_quote(self, update: dict) -> None:
        """Latch invalidation before replacing the bounded latest quote."""
        if not isinstance(update, dict):
            self.counters["refused"] += 1
            return
        try:
            isin = str(update["isin"]).strip().upper()
            exchange_id = str(update["exchange_id"]).strip().upper()
            currency = str(update["currency"]).strip().upper()
            bid, ask = float(update["bid"]), float(update["ask"])
            quote_ts = _quote_time(update["observed_at"])
            if (not isin or not exchange_id or len(currency) != 3
                    or not math.isfinite(bid) or not math.isfinite(ask)
                    or bid <= 0 or ask < bid):
                raise ValueError
            normalized = {
                "isin": isin,
                "exchange_id": exchange_id,
                "currency": currency,
                "bid": bid,
                "ask": ask,
                "observed_at": quote_ts,
                "market_open": update.get("market_open") is True,
                "received_monotonic": self.monotonic(),
            }
        except (KeyError, TypeError, ValueError, OverflowError):
            self.counters["refused"] += 1
            return
        key = (isin, exchange_id)
        playbook = self._rules.get(key)
        with self._lock:
            previous = self._latest.get(key)
            if previous is not None and quote_ts < previous["observed_at"]:
                self.counters["refused"] += 1
                return
            if previous is not None:
                self.counters["coalesced"] += 1
            self.counters["received"] += 1
            if playbook is not None:
                invalidation_price = normalized["bid"] if playbook.side == "buy" else normalized["ask"]
                crossed = (
                    invalidation_price <= playbook.invalidation_price
                    if playbook.side == "buy"
                    else invalidation_price >= playbook.invalidation_price
                )
                if crossed:
                    identity = _rule_key(self.mandate, playbook)
                    self._invalidations.setdefault(identity, normalized)
            self._latest[key] = normalized
        self._wake.set()

    async def run(self, stop_event: threading.Event | None = None) -> None:
        """Evaluate at bounded cadence; quote ingestion never waits for actions."""
        stop = stop_event or threading.Event()
        while not self._closed and not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.cadence_seconds)
            self._wake.clear()
            try:
                await self.evaluate_latest()
            except Exception as exc:
                self.audit.append("fast_loop_cycle_error", {
                    "version": 1,
                    "mandate_id": self.mandate.mandate_id,
                    "mandate_revision": self.mandate.revision,
                    "error_class": type(exc).__name__,
                })
        if self._action_tasks:
            await asyncio.gather(*tuple(self._action_tasks), return_exceptions=True)

    async def evaluate_latest(self, *, force: bool = False, wait_actions: bool = False) -> None:
        instant = self.monotonic()
        with self._lock:
            latest = dict(self._latest)
            invalidations = dict(self._invalidations)
        for key, quote in latest.items():
            last = self._last_evaluated.get(key, -math.inf)
            if not force and instant - last < self.cadence_seconds:
                continue
            self._last_evaluated[key] = instant
            self.counters["evaluated"] += 1
            self._record_sample(
                self._evaluation_latencies_ms,
                max(0.0, instant - quote["received_monotonic"]) * 1000,
            )
            playbook = self._rules.get(key)
            if playbook is None:
                continue
            identity = _rule_key(self.mandate, playbook)
            invalidation = invalidations.get(identity)
            if invalidation is not None:
                if identity not in self._persisted_invalidations:
                    try:
                        await asyncio.to_thread(self._persist_invalidation, playbook, invalidation)
                    except Exception as exc:
                        self.audit.append("fast_loop_invalidation_persist_failed", {
                            "version": 1,
                            "mandate_id": self.mandate.mandate_id,
                            "decision_id": playbook.decision_id,
                            "error_class": type(exc).__name__,
                        })
                    else:
                        self._persisted_invalidations.add(identity)
                continue
            reason = self._entry_block_reason(playbook, quote)
            if reason is not None:
                if reason == "playbook_expired":
                    self.counters["expired"] += 1
                continue
            price = quote["ask"] if playbook.side == "buy" else quote["bid"]
            if not playbook.entry_low <= price <= playbook.entry_high:
                continue
            activation = identity
            if activation in self._activated or activation in self._inflight:
                continue
            quantity = min(playbook.max_quantity, math.floor(playbook.max_notional / price))
            if quantity < 1:
                self.counters["refused"] += 1
                continue
            self._activated.add(activation)
            self._inflight.add(activation)
            client_request_id = f"fast-{identity[:64]}"
            task = asyncio.create_task(self._dispatch(
                playbook, quote, price, quantity, client_request_id, activation,
            ))
            self._action_tasks.add(task)
            task.add_done_callback(self._action_tasks.discard)
        if wait_actions and self._action_tasks:
            await asyncio.gather(*tuple(self._action_tasks), return_exceptions=True)

    def _entry_block_reason(self, playbook: MandatePlaybook, quote: dict) -> str | None:
        instant = self.now()
        if not self.mandate.is_active(datetime.fromtimestamp(instant, timezone.utc)):
            return "mandate_expired"
        if instant >= playbook.expires_at.timestamp():
            return "playbook_expired"
        try:
            has_lease = self.lease_check()
        except Exception:
            return "daemon_lease_unavailable"
        if not has_lease:
            return "daemon_lease_lost"
        try:
            stream_healthy = self.stream_healthy()
        except Exception:
            return "stream_health_unavailable"
        if not stream_healthy:
            return "stream_unhealthy"
        try:
            kill_switch = self.store.kill_switch().active
        except Exception:
            return "kill_switch_unavailable"
        if kill_switch:
            return "kill_switch"
        if not quote["market_open"]:
            return "market_closed"
        if quote["currency"] != next(
            listing.currency for listing in self.mandate.universe
            if listing.isin == playbook.isin and listing.exchange_id == playbook.exchange_id
        ):
            return "listing_currency_changed"
        if self.monotonic() - quote["received_monotonic"] > self.stale_seconds:
            return "quote_stale"
        try:
            if self.store.protection_blocked(self.mandate.account_scope, self.mandate.environment):
                return "protection_blocked"
            cancellation = self.store.active_cancellation_for_instrument(
                playbook.isin, self.mandate.account_scope, self.mandate.environment,
            )
            if cancellation is not None:
                return "cancellation_not_confirmed"
            current = self.store.active_agent_mandate(
                self.mandate.account_scope, self.mandate.environment, now=instant,
            )
        except Exception:
            return "admission_state_unavailable"
        if current is None or current.mandate_id != self.mandate.mandate_id:
            return "active_mandate_unavailable"
        if current.revision != self.mandate.revision:
            return "mandate_revision_changed"
        return None

    def _dispatch_guard(self, playbook: MandatePlaybook, expected_price: float) -> None:
        key = (playbook.isin, playbook.exchange_id)
        identity = _rule_key(self.mandate, playbook)
        with self._lock:
            quote = self._latest.get(key)
            invalidated = identity in self._invalidations
        if quote is None or invalidated:
            raise PermissionError("fast_loop_activation_stale")
        reason = self._entry_block_reason(playbook, quote)
        current_price = quote["ask"] if playbook.side == "buy" else quote["bid"]
        if (reason is not None or not playbook.entry_low <= current_price <= playbook.entry_high
                or not math.isclose(current_price, expected_price, rel_tol=0, abs_tol=0.000001)):
            raise PermissionError("fast_loop_activation_stale")

    async def _dispatch(
        self, playbook: MandatePlaybook, quote: dict, price: float, quantity: int,
        client_request_id: str, identity: str,
    ) -> None:
        evaluated_at = self.now()
        try:
            result = await asyncio.to_thread(
                self.action,
                isin=playbook.isin,
                exchange_id=playbook.exchange_id,
                side=playbook.side,
                quantity=quantity,
                order_type="limit",
                limit_price=price,
                client_request_id=client_request_id,
                decision_id=playbook.decision_id,
                mandate_id=self.mandate.mandate_id,
                dispatch_check=lambda: self._dispatch_guard(playbook, price),
                lock_wait_callback=self._record_lock_wait,
            )
            staged_at = self.now()
            state = result.get("state", "unknown") if isinstance(result, dict) else "unknown"
            if state in {"pending_approval", "approved", "submitted"}:
                self.counters["staged"] += 1
            else:
                self.counters["refused"] += 1
            self._record_sample(
                self._latencies_ms,
                max(0.0, staged_at - quote["observed_at"]) * 1000,
            )
            self.audit.append("fast_loop_action", {
                "version": 1,
                "mandate_id": self.mandate.mandate_id,
                "mandate_revision": self.mandate.revision,
                "decision_id": playbook.decision_id,
                "isin": playbook.isin,
                "exchange_id": playbook.exchange_id,
                "side": playbook.side,
                "quantity": quantity,
                "limit_price": price,
                "stop_buffer": playbook.stop_buffer,
                "invalidation_price": playbook.invalidation_price,
                "client_request_id": client_request_id,
                "state": state,
                "quote_ts": quote["observed_at"],
                "evaluated_ts": evaluated_at,
                "staged_ts": staged_at,
                "receipt_to_stage_ms": max(0.0, staged_at - quote["observed_at"]) * 1000,
                "request_elapsed_ms": max(0.0, staged_at - evaluated_at) * 1000,
            }, intent_id=result.get("intent_id") if isinstance(result, dict) else None)
        except Exception as exc:
            self.counters["action_errors"] += 1
            self.audit.append("fast_loop_action_error", {
                "version": 1,
                "mandate_id": self.mandate.mandate_id,
                "mandate_revision": self.mandate.revision,
                "decision_id": playbook.decision_id,
                "isin": playbook.isin,
                "exchange_id": playbook.exchange_id,
                "error_class": type(exc).__name__,
                "quote_ts": quote["observed_at"],
                "evaluated_ts": evaluated_at,
                "staged_ts": self.now(),
            })
        finally:
            self._inflight.discard(identity)

    def _persist_invalidation(self, playbook: MandatePlaybook, quote: dict) -> None:
        observed_at = quote["observed_at"]
        expires_at = playbook.expires_at.timestamp()
        if observed_at >= expires_at:
            return
        identity = _rule_key(self.mandate, playbook)
        event_id = f"fast-invalidation-{identity[:48]}"
        prior = self.store.get_review_event(
            self.mandate.account_scope, self.mandate.environment, event_id,
        )
        created = False
        if prior is None:
            created = self.store.record_review_event(
                account_key=self.mandate.account_scope,
                mode=self.mandate.environment,
                event_id=event_id,
                isin=playbook.isin,
                exchange_id=playbook.exchange_id,
                reason="fast_loop_playbook_invalidation",
                observed_at=observed_at,
                expires_at=expires_at,
            )
        if created:
            self.counters["invalidated"] += 1
            self.audit.append("fast_loop_invalidation", {
                "version": 1,
                "mandate_id": self.mandate.mandate_id,
                "mandate_revision": self.mandate.revision,
                "decision_id": playbook.decision_id,
                "isin": playbook.isin,
                "exchange_id": playbook.exchange_id,
                "invalidation_price": playbook.invalidation_price,
                "observed_price": quote["bid"] if playbook.side == "buy" else quote["ask"],
                "event_id": event_id,
                "quote_ts": observed_at,
            })

    def latency_summary(self) -> dict:
        def summarize(samples: list[float]) -> dict:
            values = sorted(samples)
            if not values:
                return {"samples": 0, "p95_ms": None, "p99_ms": None}

            def percentile(fraction: float) -> float:
                index = min(len(values) - 1, math.ceil(len(values) * fraction) - 1)
                return round(values[index], 3)

            return {
                "samples": len(values),
                "p95_ms": percentile(0.95),
                "p99_ms": percentile(0.99),
            }

        return {
            "receipt_to_evaluation": summarize(self._evaluation_latencies_ms),
            "receipt_to_stage": summarize(self._latencies_ms),
        }

    def _record_sample(self, target: list[float], value: float) -> None:
        target.append(value)
        if len(target) > 10_000:
            del target[:5_000]

    def _record_lock_wait(self, seconds: float) -> None:
        self.counters["lock_wait_events"] += 1
        self.audit.append("fast_loop_lock_wait", {
            "version": 1,
            "mandate_id": self.mandate.mandate_id,
            "mandate_revision": self.mandate.revision,
            "wait_ms": max(0.0, seconds) * 1000,
        })

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        if self._action_tasks:
            await asyncio.gather(*tuple(self._action_tasks), return_exceptions=True)


class FastLoopDaemon:
    """Own one fenced, market-data-only stream for a daemon account."""

    def __init__(self, *, broker, config, store: ExecutionStore, audit: AuditLog):
        snapshot = broker.snapshot()
        account_scope = getattr(snapshot, "account_key", None)
        environment = getattr(snapshot, "account_mode", None)
        if (not isinstance(account_scope, str) or not account_scope
                or environment not in {"live", "paper"}):
            raise ValueError("fast loop requires a scoped live or paper account")
        if not callable(getattr(broker, "_client_factory", None)):
            raise ValueError("fast loop requires a Trade Republic market-data client")
        mandate = store.active_agent_mandate(account_scope, environment)
        if mandate is None or not mandate.playbook:
            raise ValueError("fast loop requires an active mandate with an armed playbook")
        if any(not rule.decision_id for rule in mandate.playbook):
            raise ValueError("fast-loop playbooks must link to recorded decisions")
        scope_digest = hashlib.sha256(
            f"{environment}\0{account_scope}".encode(),
        ).hexdigest()
        scope_id = f"fast-loop:{scope_digest}"
        self.store = store
        self.audit = audit
        self.broker = broker
        self.config = config
        self.mandate = mandate
        self.account_scope = account_scope
        self.environment = environment
        self.scope_id = scope_id
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.error: Exception | None = None
        self.thread: threading.Thread | None = None
        self.lease = store.acquire_operator_lease(
            scope_type="account",
            scope_id=scope_id,
            holder=f"fast-loop:{threading.get_ident()}",
            ttl_seconds=90,
        )
        if not self.lease.get("acquired"):
            raise RuntimeError("fast-loop daemon lease is already held")
        self.lease.pop("acquired", None)

    def start(self, timeout_seconds: float = 15) -> None:
        if self.thread is not None:
            return
        self.thread = threading.Thread(
            target=self._thread_main, name="tradingagents-fast-loop", daemon=True,
        )
        self.thread.start()
        if not self.ready.wait(timeout_seconds):
            self.stop_event.set()
            raise RuntimeError("fast-loop stream startup timed out")
        if self.error is not None:
            raise RuntimeError("fast-loop stream startup failed") from self.error

    def _thread_main(self) -> None:
        was_ready = False

        async def serve() -> None:
            nonlocal was_ready
            from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
            from tradingagents.execution.realtime_stream import (
                PersistentTradeRepublicStream,
                RealtimeStreamCache,
            )

            cache = RealtimeStreamCache(
                account_scope=self.account_scope,
                max_listings=max(1, len(self.mandate.universe)),
                max_wait_seconds=self.mandate.max_wait_seconds,
            )
            stream = PersistentTradeRepublicStream(
                self.broker._client_factory,
                account_scope=self.account_scope,
                cache=cache,
                market_data_only=True,
            )
            service = TradeRepublicService(
                broker=self.broker,
                config=self.config,
                store=self.store,
                audit=self.audit,
                operator_tier=self.mandate.tier,
            )
            evaluator = FastLoopEvaluator(
                store=self.store,
                audit=self.audit,
                mandate=self.mandate,
                action=service.request_order,
                stream_healthy=lambda: stream.cache.connected,
                lease_check=lambda: self.store.operator_lease_is_current(self.lease),
            )
            stream.on_quote = evaluator.on_quote
            listing_request = [
                {"isin": item.isin, "exchange_id": item.exchange_id}
                for item in self.mandate.universe
            ]
            renewal_stop = asyncio.Event()

            async def renew_lease() -> None:
                while not renewal_stop.is_set():
                    try:
                        await asyncio.wait_for(renewal_stop.wait(), timeout=30)
                    except asyncio.TimeoutError:
                        renewed = await asyncio.to_thread(
                            self.store.renew_operator_lease,
                            self.lease,
                            ttl_seconds=90,
                        )
                        if not renewed:
                            self.audit.append("fast_loop_lease_lost", {
                                "version": 1,
                                "mandate_id": self.mandate.mandate_id,
                                "fencing_token": self.lease["fencing_token"],
                            })
                            self.stop_event.set()
                            return

            renewal_task = None
            try:
                await stream.start()
                await stream.market_snapshot(listing_request)
                renewal_task = asyncio.create_task(renew_lease())
                self.audit.append("fast_loop_started", {
                    "version": 1,
                    "mandate_id": self.mandate.mandate_id,
                    "mandate_revision": self.mandate.revision,
                    "account_scope": self.account_scope,
                    "environment": self.environment,
                    "fencing_token": self.lease["fencing_token"],
                    "listings": len(listing_request),
                })
                self.ready.set()
                was_ready = True
                await evaluator.run(self.stop_event)
                summary = {
                    "counters": dict(evaluator.counters),
                    "latency": evaluator.latency_summary(),
                }
                self.audit.append("fast_loop_stopped", {
                    "version": 1,
                    "mandate_id": self.mandate.mandate_id,
                    **summary,
                })
            finally:
                renewal_stop.set()
                if renewal_task is not None:
                    await asyncio.gather(renewal_task, return_exceptions=True)
                await evaluator.close()
                await stream.close()

        try:
            asyncio.run(serve())
        except Exception as exc:
            self.error = exc
            if not self.ready.is_set():
                self.ready.set()
            self.audit.append("fast_loop_failed" if was_ready else "fast_loop_start_failed", {
                "version": 1,
                "mandate_id": self.mandate.mandate_id,
                "error_class": type(exc).__name__,
            })
        finally:
            if self.store.operator_lease_is_current(self.lease):
                self.store.release_operator_lease(self.lease)

    def close(self, timeout_seconds: float = 30) -> None:
        self.stop_event.set()
        if self.thread is None:
            if self.store.operator_lease_is_current(self.lease):
                self.store.release_operator_lease(self.lease)
            return
        self.thread.join(timeout_seconds)
        if self.thread.is_alive():
            raise TimeoutError("fast-loop daemon did not stop before its deadline")
