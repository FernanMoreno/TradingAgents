"""Shared read, analysis, and approval-queue operations for Trade Republic.

Every order request is only staged through the ordinary execution runner. Live
orders remain pending until an operator approves their exact intent in the
execution queue; this module has no direct approval or bypass operation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from tradingagents.dataflows.traderepublic_market_data import (
    calculate_indicators,
    candles_to_frame,
    provider_candle_range,
    require_fresh_candles,
    select_candle_history,
)
from tradingagents.evaluation.decision_context import (
    DecisionMemoryRecord,
    DecisionRecordInput,
    build_decision_context,
    normalize_candidate_isins,
)
from tradingagents.execution.approval import ApprovalPolicy, PolicyStore, needs_approval
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider
from tradingagents.execution.config import (
    DecisionContextPolicy,
    ExecutionConfig,
    load_execution_config,
)
from tradingagents.execution.gate import evaluate
from tradingagents.execution.live_authorization import (
    LiveAuthorizationError,
    build_live_evaluation_report,
    market_price_series,
    require_live_authorization,
)
from tradingagents.execution.models import CancellationRequest, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.research.models import (
    CandidateResearchResponse,
    ResearchBundle,
    ResearchCoverageGap,
    ResearchItem,
)
from tradingagents.research.traderepublic import (
    company_context as build_company_context,
    research_news as build_research_news,
)


def execution_home() -> Path:
    return Path(__import__("os").environ.get("TRADINGAGENTS_EXEC_HOME") or
                Path.home() / ".tradingagents" / "execution").expanduser()


class TradeRepublicService:
    """One normalized API shared by the CLI and the dedicated MCP server."""

    def __init__(self, *, broker=None, config: ExecutionConfig | None = None,
                 store: ExecutionStore | None = None, audit: AuditLog | None = None,
                 max_candle_age_seconds: float = 7 * 86400,
                 policy_store: PolicyStore | None = None,
                 live_report_provider=None):
        self.broker = broker or TradeRepublicBroker()
        self.config = config
        self.store = store
        self.audit = audit
        self.max_candle_age_seconds = max_candle_age_seconds
        self.policy_store = policy_store
        self.live_report_provider = live_report_provider

    def _provider_call(self, callback):
        def action(client):
            return callback(TradeRepublicProvider(client))

        async def run(client):
            return await action(client)

        return self.broker._run(run)

    @staticmethod
    async def _account(provider):
        return await provider.account_snapshot()

    @staticmethod
    async def _watchlists(provider):
        return await provider.watchlists()

    def account_snapshot(self) -> dict:
        return self._provider_call(self._account).model_dump(mode="json")

    def _decision_store(self) -> ExecutionStore:
        if self.store is None:
            self.store = ExecutionStore(execution_home() / "state.db")
        return self.store

    def _decision_candidates(self, candidate_isins: list[str] | None) -> list[dict]:
        briefs = []
        for isin in normalize_candidate_isins(candidate_isins):
            try:
                instrument = self.instrument(isin)
            except Exception as exc:
                briefs.append({
                    "isin": isin,
                    "status": "unavailable",
                    "coverage_gaps": [f"instrument lookup failed ({type(exc).__name__})"],
                })
                continue
            briefs.append({
                "instrument": instrument,
                "status": "identity_only",
                "coverage_gaps": [
                    "request quote, candles, indicators, news, and company context separately"
                ],
            })
        return briefs

    def _decision_risk_mandate(self) -> dict:
        config = self.config
        store = self._decision_store()
        if config is None:
            return {
                "status": "unavailable",
                "approval_mode": "manual",
                "automatic_dispatch_from_mcp": False,
                "limits": None,
                "permitted_universe": [],
                "kill_switch_active": store.kill_switch().active,
            }
        return {
            "status": "configured",
            "approval_mode": "manual",
            "automatic_dispatch_from_mcp": False,
            "live_execution_authorized": config.allow_live,
            "limits": config.limits.model_dump(mode="json"),
            "permitted_universe": list(config.universe),
            "sizing_mode": config.sizing_mode,
            "kill_switch_active": store.kill_switch().active,
        }

    def decision_context(self, candidate_isins: list[str] | None = None) -> dict:
        """Return bounded structured memory beside a fresh, authoritative account view."""
        account = self.account_snapshot()
        account_key = account.pop("account_key", None)
        now = datetime.now(timezone.utc)
        store = self._decision_store()
        records = (
            store.list_decision_records("account", account_key, "live", as_of=now.isoformat())
            if isinstance(account_key, str) and account_key.strip()
            else []
        )
        policy = self.config.decision_context if self.config is not None else DecisionContextPolicy()
        context = build_decision_context(
            account_snapshot=account,
            risk_mandate=self._decision_risk_mandate(),
            candidate_briefs=self._decision_candidates(candidate_isins),
            records=records,
            decision_time=now,
            policy=policy,
        )
        context["journal_status"] = "available" if account_key else "unavailable_account_identity"
        return context

    def record_decision(self, record: dict) -> dict:
        """Append a compact assertion scoped to the current authenticated account."""
        account = self.account_snapshot()
        account_key = account.get("account_key")
        if not isinstance(account_key, str) or not account_key.strip():
            raise ValueError("decision journal requires an authenticated account identity")
        try:
            supplied = DecisionRecordInput.model_validate(record)
        except Exception as exc:
            raise ValueError(f"invalid decision record ({type(exc).__name__})") from None
        now = datetime.now(timezone.utc)
        source_fingerprint = hashlib.sha256(json.dumps(
            {
                "account_key": account_key,
                "observed_at": account.get("observed_at"),
                "positions": account.get("positions", []),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        validated = DecisionMemoryRecord(
            **supplied.model_dump(),
            as_of=now,
            created_at=now,
            source_fingerprint=source_fingerprint,
        )
        recorded = self._decision_store().append_decision_record(
            "account", account_key, "live", validated.model_dump(mode="json")
        )
        return {
            "recorded": recorded,
            "decision_id": validated.decision_id,
            "as_of": validated.as_of.isoformat().replace("+00:00", "Z"),
        }

    def watchlists(self) -> list[dict]:
        return [item.model_dump(mode="json") for item in self._provider_call(self._watchlists)]

    def search(self, query: str, *, asset_type: str = "stock", page: int = 1,
               page_size: int = 20) -> list[dict]:
        async def action(provider):
            return await provider.search(query, asset_type=asset_type, page=page, page_size=page_size)

        return [item.model_dump(mode="json") for item in self._provider_call(action)]

    def instrument(self, isin: str, exchange_id: str | None = None) -> dict:
        async def action(provider):
            return await provider.instrument(isin, exchange_id)

        return self._provider_call(action).model_dump(mode="json")

    def quote(self, isin: str, exchange_id: str | None = None) -> dict:
        async def action(provider):
            return await provider.quote(isin, exchange_id)

        return self._provider_call(action).model_dump(mode="json")

    def candles(self, isin: str, *, range_: str = "1y",
                exchange_id: str | None = None) -> dict:
        provider_range = provider_candle_range(range_)

        async def action(provider):
            instrument = await provider.instrument(isin, exchange_id)
            rows = await provider.candles(isin, provider_range, exchange_id)
            rows = require_fresh_candles(rows, max_age=self.max_candle_age_seconds)
            rows = select_candle_history(rows, range_)
            frame = candles_to_frame(instrument, rows)
            return instrument, rows, frame

        instrument, rows, frame = self._provider_call(action)
        return {
            "instrument": instrument.model_dump(mode="json"),
            "source": "trade_republic",
            "requested_range": range_,
            "first_timestamp": rows[0].timestamp.isoformat(),
            "as_of": rows[-1].timestamp.isoformat(),
            "candles": [row.model_dump(mode="json") for row in rows],
            "count": len(rows),
        }

    def analyze(self, isin: str, indicators: list[str], *, range_: str = "1y",
                exchange_id: str | None = None) -> dict:
        provider_range = provider_candle_range(range_)

        async def action(provider):
            instrument = await provider.instrument(isin, exchange_id)
            rows = await provider.candles(isin, provider_range, exchange_id)
            rows = require_fresh_candles(rows, max_age=self.max_candle_age_seconds)
            rows = select_candle_history(rows, range_)
            return instrument, rows

        instrument, rows = self._provider_call(action)
        result = calculate_indicators(candles_to_frame(instrument, rows), indicators)
        result.update({
            "requested_range": range_,
            "first_timestamp": rows[0].timestamp.isoformat(),
            "candle_count": len(rows),
        })
        return result

    def research_news(
        self,
        *,
        query: str,
        start_date: str,
        end_date: str,
        limit: int = 10,
        isin: str | None = None,
        exchange_id: str | None = None,
    ) -> dict:
        identity = self.instrument(isin, exchange_id) if isin else None
        return build_research_news(
            query=query,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            identity=identity,
        )

    def company_context(
        self,
        isin: str,
        exchange_id: str | None = None,
        *,
        as_of: str | None = None,
        lookback_days: int = 365,
    ) -> dict:
        identity = self.instrument(isin, exchange_id)
        date = as_of or datetime.now(timezone.utc).date().isoformat()
        return build_company_context(
            identity=identity,
            as_of=date,
            lookback_days=lookback_days,
        )

    def research_bundle(
        self,
        isin: str,
        exchange_id: str | None = None,
        *,
        range_: str = "1y",
        indicators: list[str] | None = None,
        news_query: str | None = None,
        news_start_date: str | None = None,
        news_end_date: str | None = None,
        news_limit: int = 10,
        company_lookback_days: int = 365,
    ) -> dict:
        """Join account/favorites context with one exact candidate's evidence."""
        from tradingagents.dataflows.traderepublic_market_data import SUPPORTED_INDICATORS

        if indicators is None:
            indicators = ["rsi", "macd"]
        if not isinstance(indicators, list) or not indicators or any(
            not isinstance(value, str) or value.strip().lower() not in SUPPORTED_INDICATORS
            for value in indicators
        ):
            raise ValueError("research bundle indicators must be supported non-empty names")
        if type(news_limit) is not int or not 1 <= news_limit <= 20:
            raise ValueError("research bundle news_limit must be between 1 and 20")
        if type(company_lookback_days) is not int or not 1 <= company_lookback_days <= 3650:
            raise ValueError("company_lookback_days must be between 1 and 3650")

        identity = self.instrument(isin, exchange_id)
        symbol = identity.get("name") or identity.get("ticker") or identity["isin"]
        now = datetime.now(timezone.utc)
        end_date = news_end_date or now.date().isoformat()
        start_date = news_start_date or (now.date() - timedelta(days=30)).isoformat()
        query = news_query or str(symbol)
        gaps: list[dict] = []

        def capture(provider: str, operation, fallback):
            try:
                return operation()
            except Exception:
                gaps.append({"provider": provider, "source_name": provider, "reason": "request_failed"})
                return fallback

        account = capture("trade_republic_account", self.account_snapshot, {"status": "unavailable"})
        if isinstance(account, dict):
            account = dict(account)
            account.pop("account_key", None)
        else:
            account = {"status": "unavailable"}
        favorites = capture("trade_republic_favorites", self.watchlists, [])
        if not isinstance(favorites, list):
            favorites = []

        quote = capture(
            "trade_republic_quote",
            lambda: self.quote(isin, exchange_id),
            None,
        )
        candles = capture(
            "trade_republic_history",
            lambda: self.candles(isin, range_=range_, exchange_id=exchange_id),
            {"candles": [], "count": 0},
        )
        analysis = capture(
            "trade_republic_indicators",
            lambda: self.analyze(isin, indicators, range_=range_, exchange_id=exchange_id),
            {},
        )
        news = capture(
            "research_news",
            lambda: self.research_news(
                query=query,
                start_date=start_date,
                end_date=end_date,
                limit=news_limit,
                isin=isin,
                exchange_id=exchange_id,
            ),
            {"items": [], "coverage_gaps": [{"provider": "multi_source", "reason": "unavailable"}]},
        )
        context = capture(
            "company_context",
            lambda: self.company_context(
                isin, exchange_id, as_of=now.date().isoformat(), lookback_days=company_lookback_days
            ),
            {"profile": {"status": "unavailable"}, "company_facts": {"items": []},
             "filings": {"items": []}, "coverage_gaps": [{"provider": "multi_source", "reason": "unavailable"}]},
        )

        def typed_items(rows) -> list[ResearchItem]:
            result = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                fields = ResearchItem.model_fields
                shaped = {name: row[name] for name in fields if name in row}
                try:
                    result.append(ResearchItem.model_validate(shaped))
                except Exception:
                    gaps.append({"provider": "research_normalization", "source_name": "research_normalization",
                                 "reason": "invalid_item"})
            return result

        news_items = typed_items(news.get("items", [])) if isinstance(news, dict) else []
        company_items: list[ResearchItem] = []
        if isinstance(context, dict):
            for group in ("company_facts", "filings", "fundamentals"):
                section = context.get(group)
                company_items.extend(typed_items(section.get("items", [])) if isinstance(section, dict) else [])
            profile = context.get("profile")
            if isinstance(profile, dict) and profile.get("status") == "available" and profile.get("content") is not None:
                try:
                    company_items.append(ResearchItem(
                        instrument_isin=identity["isin"],
                        exchange_id=identity["exchange_id"],
                        provider=str(profile.get("provider") or "company_profile"),
                        source_name="Company profile",
                        retrieved_at=now,
                        kind="fundamental",
                        content={"profile": profile["content"]},
                        vintage="current_snapshot",
                    ))
                except Exception:
                    gaps.append({"provider": "company_profile", "source_name": "company_profile",
                                 "reason": "invalid_item"})

        for source in (news, context):
            if isinstance(source, dict):
                for gap in source.get("coverage_gaps", []):
                    if isinstance(gap, dict):
                        provider = str(gap.get("provider") or "research")
                        reason = str(gap.get("reason") or "coverage_gap")
                        gaps.append({"provider": provider, "source_name": provider, "reason": reason})

        indicator_values = analysis if isinstance(analysis, dict) else {}
        instrument_fields = {name: identity[name] for name in (
            "isin", "exchange_id", "ticker", "name", "currency", "data_symbol",
        ) if identity.get(name) is not None}
        history = candles.get("candles", []) if isinstance(candles, dict) else []
        candidate_payload = {
            "instrument": instrument_fields,
            "decision_time": now.isoformat(),
            "quote": quote if isinstance(quote, dict) else None,
            "history": history if isinstance(history, list) else [],
            "indicators": indicator_values,
            "news": [item.model_dump(mode="json") for item in news_items],
            "company_context": [item.model_dump(mode="json") for item in company_items],
            "coverage_gaps": [],
        }
        for gap in gaps:
            try:
                candidate_payload["coverage_gaps"].append(ResearchCoverageGap.model_validate(gap).model_dump(mode="json"))
            except Exception:
                continue
        fingerprint_payload = {
            key: value for key, value in candidate_payload.items()
            if key != "decision_time"
        }
        candidate_payload["fingerprint"] = hashlib.sha256(json.dumps(
            fingerprint_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        candidate = ResearchBundle.model_validate(candidate_payload)
        outer_payload = {
            "decision_time": now.isoformat(),
            "account_context": account,
            "favorites_context": favorites,
            "candidate": candidate.model_dump(mode="json"),
            "coverage_gaps": candidate_payload["coverage_gaps"],
        }
        outer_payload["fingerprint"] = hashlib.sha256(json.dumps(
            {"account_context": account, "favorites_context": favorites,
             "candidate_fingerprint": candidate.fingerprint},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        return CandidateResearchResponse.model_validate(outer_payload).model_dump(mode="json")

    def orders(self, *, include_terminated: bool = False) -> list[dict]:
        async def action(provider):
            return await provider.orders_snapshot(terminated=include_terminated)

        return [row.model_dump(mode="json") for row in self._provider_call(action)]

    def cancel_order(self, order_id: str) -> dict:
        """Cancel one currently open simple order and reconcile once, without retry."""
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("a broker order id is required")
        if self.store is None:
            self.store = ExecutionStore(execution_home() / "state.db")
        if self.audit is None:
            self.audit = AuditLog(self.store)

        async def open_orders(provider):
            return await provider.orders_snapshot(terminated=False)

        candidates = [row for row in self._provider_call(open_orders) if row.order_id == order_id]
        if len(candidates) != 1:
            raise ValueError("order is not cancellable, missing, or ambiguous; refresh Trade Republic orders")
        order = candidates[0]
        active = {"accepted", "new", "open", "pending", "partially_filled", "partiallyfilled"}
        status = order.status.strip().lower().replace(" ", "_")
        if (status not in active or order.instrument is None or order.side is None
                or order.quantity is None or order.quantity <= 0
                or order.filled_quantity < 0 or order.filled_quantity > order.quantity
                or order.order_type not in {"limit", "market", "stop_market"}
                or order.order_class not in {None, "simple"} or order.parent_order_id is not None):
            raise ValueError("order is not cancellable or its broker state is incomplete")

        scope = {
            "order_id": order.order_id,
            "instrument_isin": order.instrument.isin,
            "exchange_id": order.instrument.exchange_id,
            "side": order.side,
            "quantity": float(order.quantity),
            "filled_quantity": float(order.filled_quantity),
            "order_type": order.order_type,
            "status_before": status,
            "observed_at": time.time(),
        }
        self.audit.append("traderepublic_cancel_requested", scope)
        dispatch_error = None
        try:
            self.broker.cancel(order.order_id)
        except Exception as exc:
            # Cancellation has no blind retry; reconcile by broker id even when
            # the request raised because its response may have been lost.
            dispatch_error = exc

        async def all_orders(provider):
            open_rows = await provider.orders_snapshot(terminated=False)
            terminal_rows = await provider.orders_snapshot(terminated=True)
            return open_rows + terminal_rows

        try:
            observations = [row for row in self._provider_call(all_orders) if row.order_id == order.order_id]
            unique = {row.model_dump_json(): row for row in observations}
            final = next(iter(unique.values())) if len(unique) == 1 else None
        except Exception:
            final = None

        terminal = {"canceled", "cancelled", "expired", "rejected", "filled", "executed", "complete", "completed"}
        final_status = final.status.strip().lower().replace(" ", "_") if final is not None else "unknown"
        if final_status == "cancelled":
            final_status = "canceled"
        if final_status in terminal:
            state = "filled" if final_status in {"filled", "executed", "complete", "completed"} else final_status
            event = "traderepublic_cancel_race" if state == "filled" else "traderepublic_cancel_confirmed"
            confirmed = state == "canceled"
        elif isinstance(dispatch_error, BrokerError) and not isinstance(dispatch_error, BrokerUnknownResult):
            state, event, confirmed = "cancellation_rejected", "traderepublic_cancel_rejected", False
        elif final_status in active:
            state, event, confirmed = "cancel_pending", "traderepublic_cancel_pending", False
        else:
            state, event, confirmed = "unknown", "traderepublic_cancel_unknown", False

        result = {
            **scope,
            "state": state,
            "status_after": final_status,
            "confirmed": confirmed,
            "error_type": type(dispatch_error).__name__ if dispatch_error is not None else None,
            "observed_at": time.time(),
        }
        self.audit.append(event, result)
        return result

    @staticmethod
    def _cancel_scope(snapshot):
        account_key = getattr(snapshot, "account_key", None)
        mode = getattr(snapshot, "account_mode", None)
        if not isinstance(account_key, str) or not account_key.strip() or mode not in {"live", "paper"}:
            raise ValueError("cancellation_account_scope_unavailable")
        # Account keys are already opaque hashes for Trade Republic. Hash again
        # so injected/fake adapters cannot persist their raw account label here.
        key = hashlib.sha256(account_key.encode("utf-8")).hexdigest()[:32]
        return key, mode

    @staticmethod
    def public_cancellation_request(request: dict) -> dict:
        """Return approval-safe request details without its scope key or nonce."""
        result = {key: value for key, value in request.items() if key not in {"account_key", "nonce"}}
        for field in ("quantity", "filled_quantity"):
            if field in result:
                result[field] = float(result[field])
        result["replacement_allowed"] = result.get("state") in {
            "canceled", "filled", "rejected", "expired",
        }
        return result

    def request_cancel_order(self, order_id: str) -> dict:
        """Stage one exact open order for owner approval; never dispatch here."""
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("a broker order id is required")
        store = self._decision_store()
        if self.audit is None:
            self.audit = AuditLog(store)

        async def open_orders(provider):
            return await provider.orders_snapshot(terminated=False)

        candidates = [row for row in self._provider_call(open_orders) if row.order_id == order_id]
        if len(candidates) != 1:
            return {
                "state": "rejected", "reason": "order_not_cancellable", "order_id": order_id,
                "replacement_allowed": True,
            }
        order = candidates[0]
        status = order.status.strip().lower().replace(" ", "_")
        status = {"partiallyfilled": "partially_filled", "cancelled": "canceled"}.get(status, status)
        active = {"accepted", "new", "open", "pending", "partially_filled"}
        if (status not in active or order.instrument is None or order.side is None
                or order.quantity is None or not order.quantity.is_finite() or order.quantity <= 0
                or not order.filled_quantity.is_finite() or order.filled_quantity < 0
                or order.filled_quantity > order.quantity
                or order.order_type not in {"limit", "market", "stop_market"}
                or order.order_class not in {None, "simple"} or order.parent_order_id is not None):
            return {
                "state": "rejected", "reason": "order_not_cancellable", "order_id": order_id,
                "status_before": status, "replacement_allowed": True,
            }

        account_key, mode = self._cancel_scope(self.broker.snapshot())
        now = datetime.now(timezone.utc)
        request = CancellationRequest(
            request_id=uuid4().hex,
            account_key=account_key,
            mode=mode,
            order_id=order.order_id,
            instrument_isin=order.instrument.isin,
            exchange_id=order.instrument.exchange_id,
            side=order.side,
            quantity=order.quantity,
            filled_quantity=order.filled_quantity,
            order_type=order.order_type,
            status_before=status,
            state="pending_approval",
            requested_at=now,
            expires_at=now + timedelta(minutes=30),
            nonce=secrets.token_hex(16),
        )
        saved = store.create_cancellation_request(request)
        event = (
            "traderepublic_cancel_approval_pending"
            if saved["request_id"] == request.request_id
            else "traderepublic_cancel_request_reused"
        )
        self.audit.append(event, {
            "request_id": saved["request_id"], "order_id": saved["order_id"],
            "instrument_isin": saved["instrument_isin"], "status_before": saved["status_before"],
            "filled_quantity": saved["filled_quantity"], "mode": saved["mode"],
            "state": saved["state"],
        })
        return self.public_cancellation_request(saved)

    def _reconcile_cancel_request(self, request: dict) -> dict:
        try:
            account_key, mode = self._cancel_scope(self.broker.snapshot())
        except Exception:
            account_key, mode = None, None
        if account_key != request["account_key"] or mode != request["mode"]:
            store = self._decision_store()
            if request["state"] == "unknown" and request.get("reason") == "account_scope_changed":
                return self.public_cancellation_request(request)
            changed = store.transition_cancellation_request(
                request["request_id"], {request["state"]}, "unknown",
                reason="account_scope_changed",
            )
            if changed:
                if self.audit is None:
                    self.audit = AuditLog(store)
                self.audit.append("traderepublic_cancel_scope_mismatch", {
                    "request_id": request["request_id"], "order_id": request["order_id"],
                    "prior_state": request["state"], "state": "unknown",
                })
            return self.public_cancellation_request(
                store.get_cancellation_request(request["request_id"]) or request
            )

        async def all_orders(provider):
            rows = await provider.orders_snapshot(terminated=False)
            return rows + await provider.orders_snapshot(terminated=True)

        store = self._decision_store()
        try:
            observations = [
                row for row in self._provider_call(all_orders) if row.order_id == request["order_id"]
            ]
            unique = {row.model_dump_json(): row for row in observations}
            order = next(iter(unique.values())) if len(unique) == 1 else None
        except Exception:
            order = None
        status = order.status.strip().lower().replace(" ", "_") if order is not None else "unknown"
        status = {
            "partiallyfilled": "partially_filled", "cancelled": "canceled",
            "executed": "filled", "complete": "filled", "completed": "filled",
        }.get(status, status)
        if status == "canceled":
            state = "canceled"
        elif status == "filled":
            state = "filled"
        elif status in {"expired", "rejected"}:
            state = status
        elif status in {"accepted", "new", "open", "pending", "partially_filled"}:
            state = request["state"] if request["state"] in {"denied", "approval_expired"} else "cancel_pending"
        else:
            state = "unknown"
        changed = store.transition_cancellation_request(
            request["request_id"], {request["state"]}, state,
            status_after=status, reason=None if state == "canceled" else "status_reconciliation",
        )
        if changed and (state != request["state"] or status != request.get("status_after")):
            if self.audit is None:
                self.audit = AuditLog(store)
            self.audit.append("traderepublic_cancel_reconciled", {
                "request_id": request["request_id"], "order_id": request["order_id"],
                "prior_state": request["state"], "state": state,
                "status_after": status,
            })
        saved = store.get_cancellation_request(request["request_id"]) or request
        return self.public_cancellation_request(saved)

    def dispatch_cancel_request(self, request_id: str) -> dict:
        """Dispatch once after CLI owner approval, then reconcile by broker id."""
        store = self._decision_store()
        request = store.get_cancellation_request(request_id)
        if request is None:
            raise ValueError("unknown_cancellation_request")
        state = request["state"]
        if state == "pending_approval":
            return self.public_cancellation_request(request)
        if state in {"canceled", "filled", "rejected", "expired"}:
            return self.public_cancellation_request(request)
        if state in {"denied", "approval_expired", "cancel_pending", "unknown"}:
            return self._reconcile_cancel_request(request)
        if state != "approved":
            return self.public_cancellation_request(request)
        try:
            account_key, mode = self._cancel_scope(self.broker.snapshot())
        except Exception:
            account_key, mode = None, None
        if account_key != request["account_key"] or mode != request["mode"]:
            changed = store.transition_cancellation_request(
                request_id, {"approved"}, "unknown", reason="account_scope_changed",
            )
            if changed:
                if self.audit is None:
                    self.audit = AuditLog(store)
                self.audit.append("traderepublic_cancel_scope_mismatch", {
                    "request_id": request_id, "order_id": request["order_id"],
                    "prior_state": "approved", "state": "unknown",
                })
            current = store.get_cancellation_request(request_id)
            return self.public_cancellation_request(current or request)
        if not store.transition_cancellation_request(
            request_id, {"approved"}, "cancel_pending", reason="dispatch_started",
        ):
            current = store.get_cancellation_request(request_id)
            return self.public_cancellation_request(current or request)
        if self.audit is None:
            self.audit = AuditLog(store)
        self.audit.append("traderepublic_cancel_dispatch_started", {
            "request_id": request_id, "order_id": request["order_id"],
            "account_mode": request["mode"],
        })

        try:
            result = self.cancel_order(request["order_id"])
            final_state = result.get("state", "unknown")
            status_after = result.get("status_after")
            reason = result.get("error_type")
            if final_state not in {"canceled", "filled", "expired", "rejected", "cancel_pending", "unknown"}:
                final_state = "unknown"
        except Exception as exc:
            final_state = "unknown"
            status_after = "unknown"
            reason = type(exc).__name__
        changed = store.transition_cancellation_request(
            request_id, {"cancel_pending"}, final_state,
            status_after=status_after, reason=reason,
        )
        if changed:
            self.audit.append("traderepublic_cancel_request_resolved", {
                "request_id": request_id, "order_id": request["order_id"],
                "state": final_state, "status_after": status_after,
                "reason": reason,
            })
        saved = store.get_cancellation_request(request_id) or request
        return self.public_cancellation_request(saved)

    def reconcile_cancel_request(self, request_id: str) -> dict:
        """Refresh an unresolved cancellation's broker status without dispatching."""
        request = self._decision_store().get_cancellation_request(request_id)
        if request is None:
            raise ValueError("unknown_cancellation_request")
        if request["state"] in {"denied", "approval_expired", "cancel_pending", "unknown"}:
            return self._reconcile_cancel_request(request)
        return self.public_cancellation_request(request)

    def _runtime(self):
        if self.config is None:
            self.config = load_execution_config(execution_home() / "execution.yaml")
        if self.store is None:
            self.store = ExecutionStore(execution_home() / "state.db")
        if self.audit is None:
            self.audit = AuditLog(self.store)
        return self.config, self.store, self.audit

    def _approval_policy_store(self) -> PolicyStore:
        if self.policy_store is None:
            self.policy_store = PolicyStore(execution_home() / "approval_policy.yaml")
        return self.policy_store

    def _live_evaluation_report(self, config, store):
        if self.live_report_provider is not None:
            return self.live_report_provider(config, store)
        return build_live_evaluation_report(config, store, market_price_series)

    def _intent(self, *, isin: str, exchange_id: str | None, side: str,
                quantity: int, order_type: str, limit_price: float | None,
                snapshot, account_currency: str, quote) -> OrderIntent:
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("quantity must be a positive whole number")
        if order_type not in {"limit", "market"}:
            raise ValueError("only market and limit orders are supported by the guarded order path")
        identity: InstrumentIdentity = quote.instrument
        if identity.currency is None or identity.currency != account_currency:
            raise ValueError("order currency must match the Trade Republic cash currency")
        if snapshot.account_mode not in {"live", "paper"}:
            raise ValueError("order requests require a known paper or live account snapshot")

        direction = OrderSide(side)
        reference = float(quote.ask if direction == OrderSide.BUY else quote.bid)
        band = self.config.limits.price_band_pct / 100
        if order_type == "limit":
            if limit_price is None or not math.isfinite(limit_price) or limit_price <= 0:
                raise ValueError("a positive limit_price is required for a limit order")
            bound = float(limit_price)
        else:
            if limit_price is not None:
                if not math.isfinite(limit_price) or limit_price <= 0:
                    raise ValueError("market price bound must be finite and positive")
                bound = float(limit_price)
            else:
                raw = Decimal(str(reference)) * Decimal(str(1 + band if side == "buy" else 1 - band))
                rounding = ROUND_CEILING if side == "buy" else ROUND_FLOOR
                bound = float(raw.quantize(Decimal("0.01"), rounding=rounding))

        now = datetime.now(ZoneInfo("Europe/Berlin"))
        token = uuid4().hex
        stop_loss = None
        policy = self.config.protection
        if direction == OrderSide.BUY and policy is not None and policy.enabled:
            loss_pct = Decimal(str(policy.max_loss_per_position_pct))
            stop_loss = float((Decimal(str(reference)) * (1 - loss_pct / 100)).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING))
        return OrderIntent(
            intent_id=token,
            client_order_id=f"ta-{token}",
            run_id=f"traderepublic-{token}",
            ticker=identity.data_symbol or identity.ticker,
            instrument_isin=identity.isin,
            exchange_id=identity.exchange_id,
            trade_date=now.date().isoformat(),
            execution_date=now.date().isoformat(),
            side=direction,
            qty=quantity,
            order_type=order_type,
            limit_price=round(bound, 2),
            reference_price=round(reference, 4),
            stop_loss_price=stop_loss,
            rating="Buy" if direction == OrderSide.BUY else "Sell",
            sizing_source="explicit_order_request",
            mode=snapshot.account_mode,
        )

    def preview_order(self, *, isin: str, exchange_id: str | None, side: str,
                      quantity: int, order_type: str = "limit",
                      limit_price: float | None = None) -> dict:
        config, store, _audit = self._runtime()
        identity = self._provider_call(lambda provider: provider.instrument(isin, exchange_id))
        quote = self._provider_call(lambda provider: provider.quote(isin, identity.exchange_id))
        account = self._provider_call(self._account)
        if account.available_cash.currency != identity.currency:
            raise ValueError("order currency must match the Trade Republic cash currency")
        snapshot = self.broker.snapshot()
        intent = self._intent(
            isin=isin, exchange_id=identity.exchange_id, side=side,
            quantity=quantity, order_type=order_type, limit_price=limit_price,
            snapshot=snapshot, account_currency=account.available_cash.currency, quote=quote,
        )
        if (intent.side == OrderSide.BUY and intent.order_type == "market"
                and config.protection is not None and config.protection.enabled):
            raise ValueError("protected market buys are unsupported; use a limit order")
        result = evaluate(
            intent, snapshot, config, store,
            live_enabled=(snapshot.account_mode == "live"),
            protection_capabilities=self.broker.capabilities(),
        )
        return {
            "gate": {"ok": result.ok, "reason": result.reason,
                     "approved_quantity": result.intent.qty},
            "intent": result.intent.model_dump(mode="json"),
            "quote": {
                "bid": str(quote.bid), "ask": str(quote.ask),
                "last": str(quote.last) if quote.last is not None else None,
                "currency": identity.currency,
                "source": quote.source,
                "observed_at": quote.observed_at.isoformat(),
            },
            "snapshot_at": snapshot.observed_at,
        }

    def request_order(self, **request) -> dict:
        # A staged or uncertain cancellation freezes replacement orders on the
        # same listing until the broker confirms its terminal state.
        account_key, mode = self._cancel_scope(self.broker.snapshot())
        pending_cancel = self._decision_store().active_cancellation_for_instrument(
            str(request.get("isin", "")).upper(), account_key, mode,
        )
        if pending_cancel is not None and pending_cancel.get("state") in {
            "denied", "approval_expired", "cancel_pending", "unknown",
        }:
            self._reconcile_cancel_request(pending_cancel)
            pending_cancel = self._decision_store().active_cancellation_for_instrument(
                str(request.get("isin", "")).upper(), account_key, mode,
            )
        if pending_cancel is not None:
            raise ValueError("cancellation_not_confirmed")
        preview = self.preview_order(**request)
        if not preview["gate"]["ok"]:
            return {"state": "rejected_by_gate", **preview}
        config, store, audit = self._runtime()
        # Preview applies evidence once to display the authorized quantity. The
        # final runner gate receives the original requested quantity so it can
        # make that same reduction against a fresh snapshot exactly once.
        intent = OrderIntent.model_validate(preview["intent"]).model_copy(
            update={"qty": request.get("quantity")}
        )
        approval = ApprovalPolicy(mode="manual")
        live_receipt = None
        if intent.mode == "live":
            policy = self._approval_policy_store().current()
            if policy.allow_live_auto and policy.mode in {"auto", "rules"}:
                approval = policy
                manual_required, _reason = needs_approval(
                    intent, intent.evidence_strength, policy, config.limits,
                )
                if not manual_required:
                    try:
                        live_receipt = require_live_authorization(
                            config,
                            mode=os.environ.get("TRADINGAGENTS_EXEC_MODE", "paper").strip().lower(),
                            confirmation=os.environ.get("TRADINGAGENTS_LIVE_CONFIRM", "").strip(),
                            capabilities=self.broker.capabilities,
                            evaluation_report=lambda: self._live_evaluation_report(config, store),
                            kill_switch_active=lambda: store.kill_switch().active,
                        )
                    except LiveAuthorizationError as exc:
                        audit.append("live_auto_authorization_denied", {
                            "reason": exc.code,
                            "policy_hash": policy.hash(),
                        }, intent_id=intent.intent_id)
                        return {
                            "state": "rejected_by_live_gate",
                            "reason": exc.code,
                            "intent_id": intent.intent_id,
                            "ticker": intent.ticker,
                            "side": intent.side.value,
                            "quantity": intent.qty,
                        }
                    live_receipt = replace(live_receipt, policy_hash=policy.hash())
                    audit.append("live_auto_authorized", {
                        "evaluation_fingerprint": live_receipt.evaluation_fingerprint,
                        "protection_mode": live_receipt.protection_mode,
                        "checked_at": live_receipt.checked_at,
                        "policy_hash": policy.hash(),
                    }, intent_id=intent.intent_id)
        from tradingagents.execution.runner import submit_prepared_intent

        outcome = submit_prepared_intent(
            intent, config, self.broker, store, audit,
            approval=approval, live_enabled=True, live_authorization=live_receipt,
        )
        return {
            "state": outcome.state.value if outcome.state is not None else "unknown",
            "reason": outcome.reason,
            "intent_id": outcome.intent.intent_id if outcome.intent else intent.intent_id,
            "client_order_id": outcome.intent.client_order_id if outcome.intent else intent.client_order_id,
            "ticker": intent.ticker,
            "side": intent.side.value,
            "quantity": outcome.intent.qty if outcome.intent else intent.qty,
            "order_type": intent.order_type,
            "price_bound": intent.limit_price,
            "reference_price": intent.reference_price,
            "approval": (
                "live_auto_authorized; the final order gate rechecks risk and current broker state."
                if live_receipt is not None
                else "Use `tradingagents exec queue approve <intent_id>`; the daemon rechecks risk before sending."
            ),
        }
