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
    candle_coverage,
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
    market_open_series,
    market_price_series,
    require_live_authorization,
)
from tradingagents.execution.mandate import AgentMandate, mandate_request_key
from tradingagents.execution.models import CancellationRequest, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.research.models import (
    CandidateResearchResponse,
    ResearchBundle,
    ResearchCoverageGap,
    ResearchItem,
)
from tradingagents.research.provenance import enrich_research_provenance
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
                 live_report_provider=None, operator_tier: str = "stage", stream_owner=None,
                 operator_client: str | None = None, operator_lease: dict | None = None):
        self.broker = broker or TradeRepublicBroker()
        self.config = config
        self.store = store
        self.audit = audit
        self.max_candle_age_seconds = max_candle_age_seconds
        self.policy_store = policy_store
        self.live_report_provider = live_report_provider
        self.operator_tier = operator_tier
        self.operator_client = operator_client if operator_client in {
            None,
            "claude_code", "codex", "opencode", "unknown",
        } else "unknown"
        self.stream_owner = stream_owner
        self.operator_lease = operator_lease or self._operator_lease_from_environment()

    @staticmethod
    def _operator_lease_from_environment() -> dict | None:
        if os.environ.get("TRADINGAGENTS_OPERATOR_SCHEDULED") != "1":
            return None
        try:
            fencing_token = int(os.environ.get("TRADINGAGENTS_OPERATOR_LEASE_FENCE", ""))
        except ValueError:
            return {}
        return {
            "scope_type": "mandate",
            "scope_id": os.environ.get("TRADINGAGENTS_OPERATOR_LEASE_SCOPE", ""),
            "lease_id": os.environ.get("TRADINGAGENTS_OPERATOR_LEASE_ID", ""),
            "token": os.environ.get("TRADINGAGENTS_OPERATOR_LEASE_TOKEN", ""),
            "fencing_token": fencing_token,
        }

    def _assert_operator_session_lease(self) -> None:
        if os.environ.get("TRADINGAGENTS_OPERATOR_SCHEDULED") != "1":
            return
        if (not isinstance(self.operator_lease, dict)
                or not self._decision_store().operator_lease_is_current(self.operator_lease)):
            raise PermissionError("operator_session_lease_lost")

    def _realtime_stream(self):
        if self.stream_owner is None:
            from tradingagents.execution.realtime_stream import PersistentTradeRepublicStream

            account_hint = (
                getattr(self.broker, "phone", None)
                or os.environ.get("TRADINGAGENTS_TR_PHONE", "")
                or "keyring-account"
            )
            account_scope = "live:" + hashlib.sha256(account_hint.encode()).hexdigest()[:24]
            self.stream_owner = PersistentTradeRepublicStream(
                self.broker._client_factory, account_scope=account_scope,
            )
        return self.stream_owner

    async def market_snapshot(self, listings: list[dict[str, str]] | None = None) -> dict:
        owner = self._realtime_stream()
        await owner.start()
        mandate = self._decision_store().active_agent_mandate(owner.cache.account_scope, "live")
        if mandate is not None:
            allowed = {(item.isin, item.exchange_id) for item in mandate.universe}
            if listings is None:
                listings = [
                    {"isin": item.isin, "exchange_id": item.exchange_id}
                    for item in mandate.universe
                ]
            elif any(
                (str(item.get("isin", "")).upper(), str(item.get("exchange_id", "")).upper())
                not in allowed
                for item in listings
                if isinstance(item, dict)
            ):
                raise PermissionError("listing_outside_mandate")
        return await owner.market_snapshot(listings)

    async def wait_for_trigger(
        self, conditions: list[dict], timeout_seconds: float
    ) -> dict:
        self._assert_operator_session_lease()
        from tradingagents.traderepublic_triggers import (
            MAX_TRIGGER_WAIT_SECONDS,
            normalize_trigger_conditions,
        )

        normalized = normalize_trigger_conditions(conditions)
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
                or timeout_seconds > MAX_TRIGGER_WAIT_SECONDS):
            raise ValueError("timeout_seconds exceeds the configured server cap")
        owner = self._realtime_stream()
        review_requested = any(
            item["kind"] == "review_pending" for item in normalized
        )
        store = None
        started = time.monotonic()
        if review_requested:
            await owner.start()
            store = self._decision_store()
            events = store.list_review_events(
                owner.cache.account_scope, "live", now=time.time(),
            )
            await owner.cache.synchronize_review_events(events)
        result = await owner.wait_for_trigger(normalized, timeout_seconds)
        while review_requested and result.get("kind") == "review_pending":
            self._assert_operator_session_lease()
            event_id = result.get("event_id")
            still_pending = store.list_review_events(
                owner.cache.account_scope, "live", now=time.time(),
            )
            if any(event["event_id"] == event_id for event in still_pending):
                return result
            if isinstance(event_id, str):
                await owner.cache.remove_review_events([event_id])
            remaining = float(timeout_seconds) - (time.monotonic() - started)
            if remaining <= 0:
                return {
                    "status": "timeout",
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                }
            result = await owner.wait_for_trigger(normalized, remaining)
        if result.get("kind") == "review_pending":
            self._assert_operator_session_lease()
        return result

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

    @staticmethod
    def _active_mandate(store: ExecutionStore, snapshot) -> AgentMandate | None:
        account_scope = getattr(snapshot, "account_key", None)
        environment = getattr(snapshot, "account_mode", None)
        if not isinstance(account_scope, str) or not account_scope or environment not in {
            "live", "paper", "shadow", "blind",
        }:
            return None
        return store.active_agent_mandate(account_scope, environment)

    def _effective_tier(self, mandate: AgentMandate | None) -> str:
        ranks = {"analyze": 0, "stage": 1, "live_auto_bounded": 2}
        server_tier = self.operator_tier if self.operator_tier in ranks else "stage"
        if mandate is None:
            return server_tier
        return min((server_tier, mandate.tier), key=lambda tier: ranks[tier])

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

    def _decision_evaluation_results(self, *, store, account_key: str, account_mode: str,
                                     as_of: datetime, records: list[dict]) -> list[dict]:
        persisted = store.list_decision_evaluation_results(
            "account", account_key, account_mode, as_of=as_of.isoformat(),
            limit=(self.config.decision_context.max_records if self.config is not None else 10),
        )
        known = {item["decision_id"] for item in persisted}
        from tradingagents.default_config import DEFAULT_CONFIG

        benchmark = str(DEFAULT_CONFIG.get("benchmark_ticker") or "SPY").strip().upper()
        for record in records:
            decision_id = record.get("decision_id")
            if not isinstance(decision_id, str) or decision_id in known:
                continue
            claim = {
                "schema_version": 1,
                "decision_id": decision_id,
                "decision_as_of": record.get("as_of"),
                "available_as_of": as_of.isoformat().replace("+00:00", "Z"),
                "environment": "shadow" if account_key.startswith("shadow:") else account_mode,
                "execution_status": "unavailable",
                "orders": None,
                "filled_quantity": None,
                "open_order_quantity": None,
                "unresolved_quantity": None,
                "cancelled_quantity": None,
                "fees": None,
                "currency": None,
                "realized_pnl": None,
                "open_exposure": None,
                "hypothetical_horizon_returns": {
                    "5d": {"return_pct": None, "benchmark": benchmark,
                           "missing_reason": "historical_result_not_available"},
                    "20d": {"return_pct": None, "benchmark": benchmark,
                            "missing_reason": "historical_result_not_available"},
                },
                "missing_data_reasons": [
                    "verified_fill_result_not_persisted",
                    "instrument_currency_not_verified",
                    "historical_price_result_not_persisted",
                ],
            }
            claim["source_fingerprint"] = hashlib.sha256(json.dumps(
                {key: value for key, value in claim.items() if key != "available_as_of"},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            persisted.append(claim)
            if len(persisted) >= (self.config.decision_context.max_records if self.config else 10):
                break
        return persisted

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

    def decision_context(
        self, candidate_isins: list[str] | None = None, client_request_id: str | None = None,
        mandate_id: str | None = None,
    ) -> dict:
        """Return bounded structured memory beside a fresh, authoritative account view."""
        account = self.account_snapshot()
        account_key = account.pop("account_key", None)
        account_mode = account.get("account_mode", "live")
        if account_mode not in {"live", "paper"}:
            account_mode = "live"
        now = datetime.now(timezone.utc)
        store = self._decision_store()
        records = (
            store.list_decision_records("account", account_key, account_mode, as_of=now.isoformat())
            if isinstance(account_key, str) and account_key.strip()
            else []
        )
        if isinstance(account_key, str) and account_key.strip():
            self._decision_evaluation_results(
                store=store, account_key=account_key, account_mode=account_mode,
                as_of=now, records=records,
            )

        now = datetime.now(timezone.utc)
        records = (
            store.list_decision_records("account", account_key, account_mode, as_of=now.isoformat())
            if isinstance(account_key, str) and account_key.strip()
            else []
        )
        execution_results = (
            store.list_decision_evaluation_results(
                "account", account_key, account_mode, as_of=now.isoformat(),
                limit=(self.config.decision_context.max_records if self.config is not None else 10),
            )
            if isinstance(account_key, str) and account_key.strip() else []
        )
        result_ids = {item["decision_id"] for item in execution_results}
        execution_results.extend(
            item for item in self._decision_evaluation_results(
                store=store, account_key=account_key, account_mode=account_mode,
                as_of=now, records=records,
            )
            if item.get("decision_id") not in result_ids
        )
        policy = self.config.decision_context if self.config is not None else DecisionContextPolicy()
        context = build_decision_context(
            account_snapshot=account,
            risk_mandate=self._decision_risk_mandate(),
            candidate_briefs=self._decision_candidates(candidate_isins),
            records=records,
            decision_time=now,
            policy=policy,
            execution_results=execution_results,
        )
        context["journal_status"] = "available" if account_key else "unavailable_account_identity"
        mandate = (
            store.active_agent_mandate(account_key, account_mode)
            if isinstance(account_key, str) and account_key else None
        )
        context["active_mandate"] = (
            {
                "mandate_id": mandate.mandate_id,
                "revision": mandate.revision,
                "environment": mandate.environment,
                "tier": mandate.tier,
                "universe": [item.model_dump(mode="json") for item in mandate.universe],
                "max_orders_per_session": mandate.max_orders_per_session,
                "max_notional_per_session": mandate.max_notional_per_session,
                "valid_from": mandate.valid_from.isoformat(),
                "valid_until": mandate.valid_until.isoformat(),
                "max_wait_seconds": mandate.max_wait_seconds,
                "max_session_minutes": mandate.max_session_minutes,
                "playbook": [item.model_dump(mode="json") for item in mandate.playbook],
            }
            if mandate is not None else None
        )
        context["request_status"] = None
        if (mandate is not None and isinstance(client_request_id, str)
                and client_request_id.strip()):
            context["request_status"] = store.get_mandate_request(
                environment=account_mode, account_scope=account_key, mandate_id=mandate_id or mandate.mandate_id,
                operation="order", client_request_id=client_request_id,
            )
        return context

    def record_decision(self, record: dict) -> dict:
        """Append a compact assertion scoped to the current authenticated account."""
        self._assert_operator_session_lease()
        account = self.account_snapshot()
        account_key = account.get("account_key")
        account_mode = account.get("account_mode", "live")
        if account_mode not in {"live", "paper"}:
            account_mode = "live"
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
        self._assert_operator_session_lease()
        recorded = self._decision_store().append_decision_record(
            "account", account_key, account_mode, validated.model_dump(mode="json")
        )
        return {
            "recorded": recorded,
            "decision_id": validated.decision_id,
            "acknowledged_event_ids": list(validated.review_event_ids),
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
        return self._instrument_model(isin, exchange_id).model_dump(mode="json")

    def _instrument_model(self, isin: str, exchange_id: str | None = None) -> InstrumentIdentity:
        async def action(provider):
            return await provider.instrument(isin, exchange_id)

        return self._provider_call(action)

    def quote(self, isin: str, exchange_id: str | None = None) -> dict:
        async def action(provider):
            return await provider.quote(isin, exchange_id)

        return self._provider_call(action).model_dump(mode="json")

    def _quote_for_identity(self, identity: InstrumentIdentity) -> dict:
        async def action(provider):
            return await provider.quote_for_identity(identity)

        return self._provider_call(action).model_dump(mode="json")

    def candles(self, isin: str, *, range_: str = "1y",
                exchange_id: str | None = None) -> dict:
        instrument, rows = self._instrument_and_candles(isin, exchange_id, range_)
        frame = candles_to_frame(
            instrument, rows, requested_range=range_,
        )
        return {
            "instrument": instrument.model_dump(mode="json"),
            "source": "trade_republic",
            "requested_range": range_,
            "first_timestamp": rows[0].timestamp.isoformat(),
            "as_of": rows[-1].timestamp.isoformat(),
            "candles": [row.model_dump(mode="json") for row in rows],
            "count": len(rows),
            "data_timestamp": rows[-1].timestamp.isoformat(),
            "coverage": candle_coverage(frame, range_),
        }

    def analyze(self, isin: str, indicators: list[str], *, range_: str = "1y",
                exchange_id: str | None = None) -> dict:
        instrument, rows = self._instrument_and_candles(isin, exchange_id, range_)
        return self._analyze_rows(instrument, rows, indicators, range_)

    def _instrument_and_candles(
        self, isin: str, exchange_id: str | None, range_: str
    ) -> tuple[InstrumentIdentity, list]:
        provider_range = provider_candle_range(range_)
        cutoff = datetime.now(timezone.utc)

        async def action(provider):
            instrument = await provider.instrument(isin, exchange_id)
            rows = await provider.candles(
                instrument.isin, provider_range, instrument.exchange_id
            )
            return instrument, rows

        instrument, rows = self._provider_call(action)
        rows = require_fresh_candles(rows, now=cutoff, max_age=self.max_candle_age_seconds)
        rows = select_candle_history(rows, range_)
        candles_to_frame(instrument, rows, decision_cutoff=cutoff, requested_range=range_)
        return instrument, rows

    def _candles_for_identity(
        self, instrument: InstrumentIdentity, range_: str, *, decision_cutoff: datetime | None = None
    ) -> list:
        provider_range = provider_candle_range(range_)
        cutoff = decision_cutoff or datetime.now(timezone.utc)

        async def action(provider):
            return await provider.candles(
                instrument.isin, provider_range, instrument.exchange_id
            )

        rows = self._provider_call(action)
        rows = require_fresh_candles(rows, now=cutoff, max_age=self.max_candle_age_seconds)
        rows = select_candle_history(rows, range_)
        candles_to_frame(instrument, rows, decision_cutoff=cutoff, requested_range=range_)
        return rows

    @staticmethod
    def _analyze_rows(
        instrument: InstrumentIdentity, rows: list, indicators: list[str], range_: str,
        *, decision_cutoff: datetime | None = None,
    ) -> dict:
        cutoff = decision_cutoff or datetime.now(timezone.utc)
        result = calculate_indicators(
            candles_to_frame(instrument, rows, decision_cutoff=cutoff, requested_range=range_),
            indicators,
            decision_cutoff=cutoff,
            requested_range=range_,
        )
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
        return self._research_news_for_identity(
            query=query,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            identity=identity,
        )

    @staticmethod
    def _research_news_for_identity(
        *, query: str, start_date: str, end_date: str, limit: int, identity: dict | None
    ) -> dict:
        return build_research_news(
            query=query, start_date=start_date, end_date=end_date,
            limit=limit, identity=identity,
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
        return self._company_context_for_identity(
            identity=identity,
            as_of=date,
            lookback_days=lookback_days,
        )

    @staticmethod
    def _company_context_for_identity(
        *, identity: dict, as_of: str, lookback_days: int
    ) -> dict:
        return build_company_context(identity=identity, as_of=as_of, lookback_days=lookback_days)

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
        include_history: bool = True,
        include_portfolio_context: bool = True,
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
        if type(include_history) is not bool or type(include_portfolio_context) is not bool:
            raise ValueError("research bundle include flags must be booleans")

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

        if include_portfolio_context:
            account = capture("trade_republic_account", self.account_snapshot, {"status": "unavailable"})
            if isinstance(account, dict):
                account = dict(account)
                account.pop("account_key", None)
            else:
                account = {"status": "unavailable"}
            favorites = capture("trade_republic_favorites", self.watchlists, [])
            if not isinstance(favorites, list):
                favorites = []
        else:
            account = {}
            favorites = []

        instrument_model = InstrumentIdentity.model_validate(identity)
        quote = capture(
            "trade_republic_quote",
            lambda: self._quote_for_identity(instrument_model),
            None,
        )
        rows = capture(
            "trade_republic_history",
            lambda: self._candles_for_identity(
                instrument_model, range_, decision_cutoff=now,
            ),
            [],
        )
        analysis = capture(
            "trade_republic_indicators",
            lambda: self._analyze_rows(
                instrument_model, rows, indicators, range_, decision_cutoff=now,
            ),
            {},
        )
        news = capture(
            "research_news",
            lambda: self._research_news_for_identity(
                query=query,
                start_date=start_date,
                end_date=end_date,
                limit=news_limit,
                identity=identity,
            ),
            {"items": [], "coverage_gaps": [{"provider": "multi_source", "reason": "unavailable"}]},
        )
        context = capture(
            "company_context",
            lambda: self._company_context_for_identity(
                identity=identity,
                as_of=now.date().isoformat(),
                lookback_days=company_lookback_days,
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

        news_items = enrich_research_provenance(news_items)
        company_items = enrich_research_provenance(company_items)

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
        history = [row.model_dump(mode="json") for row in rows] if include_history else []
        candidate_payload = {
            "instrument": instrument_fields,
            "decision_time": now.isoformat(),
            "quote": quote if isinstance(quote, dict) else None,
            "history": history,
            "history_included": include_history,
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
            "portfolio_context_included": include_portfolio_context,
            "candidate": candidate.model_dump(mode="json"),
            "coverage_gaps": candidate_payload["coverage_gaps"],
        }
        outer_payload["fingerprint"] = hashlib.sha256(json.dumps(
            {"account_context": account, "favorites_context": favorites,
             "portfolio_context_included": include_portfolio_context,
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
        if account_key.startswith("shadow:"):
            key = f"shadow:{key}"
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

    @staticmethod
    def _mandate_cancel_replay(saved: dict, store: ExecutionStore) -> dict:
        linked_id = saved.get("linked_request_id")
        linked = store.get_cancellation_request(linked_id) if isinstance(linked_id, str) else None
        state = linked.get("state") if linked is not None else saved.get("state", "unknown")
        if state == "reserved":
            state = "unknown"
        return {
            "state": state,
            "reason": "existing_request_state; reconcile before any retry",
            "request_id": linked_id,
            "order_id": saved.get("order_id"),
            "client_request_id": saved.get("client_request_id"),
            "decision_id": saved.get("decision_id"),
            "mandate_id": saved.get("mandate_id"),
            "idempotent_replay": True,
            "replacement_allowed": bool(linked and linked.get("state") in {
                "canceled", "filled", "rejected", "expired",
            }),
        }

    def request_cancel_order(
        self, order_id: str, *, client_request_id: str | None = None,
        decision_id: str | None = None, mandate_id: str | None = None,
    ) -> dict:
        """Stage one exact open order for owner approval; never dispatch here."""
        self._assert_operator_session_lease()
        if self.operator_tier == "analyze":
            raise PermissionError("agent tier does not permit cancellation requests")
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("a broker order id is required")
        store = self._decision_store()
        if self.audit is None:
            self.audit = AuditLog(store)
        snapshot = self.broker.snapshot()
        account_scope = getattr(snapshot, "account_key", None)
        environment = getattr(snapshot, "account_mode", None)
        if not isinstance(account_scope, str) or not account_scope or environment not in {"live", "paper"}:
            raise ValueError("mandate_account_scope_unavailable")
        operator_clients = {"claude_code", "codex", "opencode"}
        if self.operator_client is not None and self.operator_client not in operator_clients:
            raise PermissionError("operator_client_identity_unavailable")
        mandated = self.operator_client in operator_clients or any(
            value is not None for value in (client_request_id, decision_id, mandate_id)
        )
        if mandated and (
            not isinstance(client_request_id, str) or not client_request_id
            or not isinstance(decision_id, str) or not decision_id
            or not isinstance(mandate_id, str) or not mandate_id
        ):
            raise PermissionError("mandated_cancellation_requires_request_key_and_decision")
        if mandated:
            prior = store.get_mandate_request(
                environment=environment, account_scope=account_scope,
                mandate_id=mandate_id, operation="cancel", client_request_id=client_request_id,
            )
            if prior is not None:
                original_payload = prior.get("request_payload")
                if not isinstance(original_payload, dict):
                    raise ValueError("cancellation request has no recoverable payload")
                payload = dict(original_payload)
                payload.update({
                    "order_id": order_id, "mandate_id": mandate_id,
                    "client_request_id": client_request_id, "decision_id": decision_id,
                    "operator_client": self.operator_client,
                })
                saved = store.reserve_mandate_request(
                    environment=environment, account_scope=account_scope,
                    mandate_id=mandate_id, operation="cancel",
                    client_request_id=client_request_id, payload=payload, notional=0,
                )
                return self._mandate_cancel_replay(saved, store)
            mandate = store.active_agent_mandate(account_scope, environment)
            if mandate is None or mandate.mandate_id != mandate_id:
                raise PermissionError("active_mandate_unavailable")
            if self._effective_tier(mandate) == "analyze":
                raise PermissionError("agent tier does not permit cancellation requests")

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

        if mandated:
            listing = (order.instrument.isin, order.instrument.exchange_id)
            if listing not in {(item.isin, item.exchange_id) for item in mandate.universe}:
                raise PermissionError("listing_outside_mandate")
            payload = {
                "mandate_id": mandate.mandate_id, "mandate_revision": mandate.revision,
                "client_request_id": client_request_id, "decision_id": decision_id,
                "operator_client": self.operator_client, "order_id": order.order_id,
                "isin": order.instrument.isin, "exchange_id": order.instrument.exchange_id,
                "side": getattr(order.side, "value", str(order.side)),
                "quantity": str(order.quantity),
                "filled_quantity": str(order.filled_quantity), "order_type": order.order_type,
                "status_before": status,
            }
            reservation = store.reserve_mandate_request(
                environment=environment, account_scope=account_scope,
                mandate_id=mandate.mandate_id, operation="cancel",
                client_request_id=client_request_id, payload=payload, notional=0,
            )
            if not reservation["created"]:
                return self._mandate_cancel_replay(reservation, store)
            mandate_request_key = reservation["request_key"]

        account_key, mode = self._cancel_scope(snapshot)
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
            mandate_id=mandate.mandate_id if mandated else None,
            mandate_revision=mandate.revision if mandated else None,
            operator_client=self.operator_client if mandated else None,
            client_request_id=client_request_id if mandated else None,
            decision_id=decision_id if mandated else None,
        )
        with store.execution_lock():
            saved = store.create_cancellation_request(request)
        if mandated:
            store.update_mandate_request(
                mandate_request_key, state="pending_approval", linked_request_id=saved["request_id"],
            )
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
            "mandate_id": mandate.mandate_id if mandated else None,
            "mandate_revision": mandate.revision if mandated else None,
            "client": self.operator_client if mandated else None,
            "client_request_id": client_request_id if mandated else None,
            "decision_id": decision_id if mandated else None,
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
        return build_live_evaluation_report(config, store, market_price_series, market_open_series)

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
            instrument_currency=identity.currency,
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
        snapshot = self.broker.snapshot()
        if isinstance(snapshot.account_key, str) and snapshot.account_key.startswith("shadow:"):
            from types import SimpleNamespace

            account = SimpleNamespace(available_cash=SimpleNamespace(currency=snapshot.currency))
        else:
            account = self._provider_call(self._account)
        if account.available_cash.currency != identity.currency:
            raise ValueError("order currency must match the Trade Republic cash currency")
        intent = self._intent(
            isin=isin, exchange_id=identity.exchange_id, side=side,
            quantity=quantity, order_type=order_type, limit_price=limit_price,
            snapshot=snapshot, account_currency=account.available_cash.currency, quote=quote,
        )
        market_open_for = getattr(self.broker, "market_open_for", None)
        if callable(market_open_for):
            try:
                snapshot = snapshot.model_copy(update={"market_open": bool(market_open_for(intent))})
            except Exception:
                snapshot = snapshot.model_copy(update={"market_open": False})
        if (intent.side == OrderSide.BUY and intent.order_type == "market"
                and config.protection is not None and config.protection.enabled):
            raise ValueError("protected market buys are unsupported; use a limit order")
        result = evaluate(
            intent, snapshot, config, store,
            live_enabled=(snapshot.account_mode == "live"),
            protection_capabilities=self.broker.capabilities(),
            persist_drawdown_observation=False,
        )
        return {
            "gate": {"ok": result.ok, "reason": result.reason,
                     "approved_quantity": result.intent.qty if result.ok else 0},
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

    @staticmethod
    def _normalized_order_value(value) -> str | None:
        if value is None:
            return None
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("order terms must be finite")
        return format(number.normalize(), "f")

    def _mandate_order_payload(
        self, *, request: dict, mandate: AgentMandate, client_request_id: str,
        decision_id: str, account_scope: str, environment: str,
    ) -> tuple[dict, str, str]:
        request_key = mandate_request_key(
            environment, account_scope, mandate.mandate_id, "order", client_request_id,
        )
        stable_id = f"agent-{request_key[:32]}"
        isin = str(request.get("isin", "")).strip().upper()
        exchange_id = str(request.get("exchange_id", "")).strip().upper()
        payload = {
            "mandate_revision": mandate.revision,
            "mandate_id": mandate.mandate_id,
            "client_request_id": client_request_id,
            "decision_id": decision_id,
            "operator_client": self.operator_client,
            "intent_id": stable_id,
            "client_order_id": f"ta-{request_key[:32]}",
            "isin": isin,
            "exchange_id": exchange_id,
            "side": str(request.get("side", "")).strip().lower(),
            "quantity": request.get("quantity"),
            "order_type": request.get("order_type", "limit"),
            "limit_price": self._normalized_order_value(request.get("limit_price")),
        }
        return payload, stable_id, request_key

    @staticmethod
    def _mandate_replay(saved: dict, store: ExecutionStore) -> dict:
        intent_id = saved.get("intent_id")
        intent = store.get_intent(intent_id) if isinstance(intent_id, str) else None
        state = intent.state.value if intent is not None else saved.get("state", "unknown")
        if state == "reserved":
            state = "unknown"
        return {
            "state": state,
            "reason": "existing_request_state; reconcile before any retry",
            "intent_id": intent_id,
            "client_order_id": saved.get("client_order_id"),
            "client_request_id": saved.get("client_request_id"),
            "decision_id": saved.get("decision_id"),
            "mandate_id": saved.get("mandate_id"),
            "requested_quantity": saved.get("quantity"),
            "approved_quantity": intent.qty if intent is not None else 0,
            "idempotent_replay": True,
        }

    def request_order(
        self, *, client_request_id: str | None = None, decision_id: str | None = None,
        mandate_id: str | None = None, dispatch_check=None, lock_wait_callback=None, **request,
    ) -> dict:
        self._assert_operator_session_lease()
        if dispatch_check is not None and not callable(dispatch_check):
            raise ValueError("dispatch check must be callable")
        if lock_wait_callback is not None and not callable(lock_wait_callback):
            raise ValueError("lock wait callback must be callable")

        def authorization_check():
            self._assert_operator_session_lease()
            if store.active_cancellation_for_instrument(
                str(request.get("isin", "")).upper(), cancel_scope, cancel_mode,
            ) is not None:
                raise PermissionError("cancellation_not_confirmed")
            if dispatch_check is not None:
                dispatch_check()

        if self.operator_tier == "analyze":
            raise PermissionError("agent tier does not permit order requests")
        store = self._decision_store()
        snapshot = self.broker.snapshot()
        account_scope = getattr(snapshot, "account_key", None)
        environment = getattr(snapshot, "account_mode", None)
        if not isinstance(account_scope, str) or not account_scope or environment not in {"live", "paper"}:
            raise ValueError("mandate_account_scope_unavailable")
        if self.operator_client is not None and self.operator_client not in {
            "claude_code", "codex", "opencode",
        }:
            raise PermissionError("operator_client_identity_unavailable")
        if mandate_id is not None and client_request_id and decision_id:
            prior = store.get_mandate_request(
                environment=environment, account_scope=account_scope,
                mandate_id=mandate_id, operation="order",
                client_request_id=client_request_id,
            )
            if prior is not None:
                saved_mandate = store.get_agent_mandate(mandate_id)
                if saved_mandate is None or saved_mandate.account_scope != account_scope:
                    raise PermissionError("mandate_scope_mismatch")
                saved_revision = int(prior["mandate_revision"])
                saved_mandate = saved_mandate.model_copy(update={"revision": saved_revision})
                payload, _stable_id, _request_key = self._mandate_order_payload(
                    request=request, mandate=saved_mandate,
                    client_request_id=client_request_id, decision_id=decision_id,
                    account_scope=account_scope, environment=environment,
                )
                return self._mandate_replay(
                    store.reserve_mandate_request(
                        environment=environment, account_scope=account_scope,
                        mandate_id=mandate_id, operation="order",
                        client_request_id=client_request_id, payload=payload, notional=0,
                    ), store,
                )
        mandate = self._active_mandate(store, snapshot)
        if self.operator_client in {"claude_code", "codex", "opencode"} and mandate is None:
            raise PermissionError("active_mandate_unavailable")
        if mandate is not None and (
            mandate_id != mandate.mandate_id or not client_request_id or not decision_id
        ):
            raise PermissionError("active_mandate_requires_request_key_and_decision")
        if mandate_id is not None and mandate is not None and mandate_id != mandate.mandate_id:
            raise PermissionError("mandate_scope_mismatch")
        if mandate is not None:
            payload, stable_id, request_key = self._mandate_order_payload(
                request=request, mandate=mandate, client_request_id=client_request_id,
                decision_id=decision_id, account_scope=account_scope, environment=environment,
            )
            allowed = {(item.isin, item.exchange_id) for item in mandate.universe}
            if (payload["isin"], payload["exchange_id"]) not in allowed:
                raise PermissionError("listing_outside_mandate")
            if self._effective_tier(mandate) == "analyze":
                raise PermissionError("agent tier does not permit order requests")
        elif any(value is not None for value in (client_request_id, decision_id, mandate_id)):
            raise PermissionError("active_mandate_unavailable")

        # A staged or uncertain cancellation freezes replacement orders on the
        # same listing until the broker confirms its terminal state.
        cancel_scope, cancel_mode = self._cancel_scope(snapshot)
        pending_cancel = store.active_cancellation_for_instrument(
            str(request.get("isin", "")).upper(), cancel_scope, cancel_mode,
        )
        if pending_cancel is not None and pending_cancel.get("state") in {
            "denied", "approval_expired", "cancel_pending", "unknown",
        }:
            self._reconcile_cancel_request(pending_cancel)
            pending_cancel = store.active_cancellation_for_instrument(
                str(request.get("isin", "")).upper(), cancel_scope, cancel_mode,
            )
        if pending_cancel is not None:
            raise ValueError("cancellation_not_confirmed")

        preview = self.preview_order(**request)
        authorization_check()
        config, store, audit = self._runtime()
        intent = OrderIntent.model_validate(preview["intent"]).model_copy(
            update={"qty": request.get("quantity")}
        )
        if mandate is not None:
            payload, stable_id, request_key = self._mandate_order_payload(
                request=request, mandate=mandate, client_request_id=client_request_id,
                decision_id=decision_id, account_scope=account_scope, environment=environment,
            )
            notional = float(request["quantity"]) * float(intent.limit_price)
            reservation = store.reserve_mandate_request(
                environment=environment, account_scope=account_scope,
                mandate_id=mandate.mandate_id, operation="order",
                client_request_id=client_request_id, payload=payload, notional=notional,
            )
            if not reservation["created"]:
                return self._mandate_replay(reservation, store)
            intent = intent.model_copy(update={
                "intent_id": stable_id,
                "client_order_id": payload["client_order_id"],
                "run_id": stable_id,
                "mandate_id": mandate.mandate_id,
                "mandate_revision": mandate.revision,
                "operator_client": self.operator_client,
                "client_request_id": client_request_id,
                "decision_id": decision_id,
                "origin": "shadow_agent" if account_scope.startswith("shadow:") else "agent",
            })
            store.update_mandate_request(request_key, state="reserved", intent_id=stable_id)
            audit.append("agent_order_reserved", {
                "mandate_id": mandate.mandate_id, "mandate_revision": mandate.revision,
                "client": self.operator_client, "client_request_id": client_request_id,
                "decision_id": decision_id, "isin": intent.instrument_isin,
                "exchange_id": intent.exchange_id, "requested_quantity": intent.qty,
                "notional": notional,
            }, intent_id=stable_id)
        if not preview["gate"]["ok"]:
            if mandate is not None:
                store.update_mandate_request(request_key, state="rejected", intent_id=stable_id)
            return {
                "state": "rejected_by_gate", "reason": preview["gate"]["reason"],
                "requested_quantity": request.get("quantity"), "approved_quantity": 0,
                "intent_id": intent.intent_id, "mandate_id": mandate.mandate_id if mandate else None,
                "client_request_id": client_request_id,
            }

        approval = ApprovalPolicy(mode="manual")
        live_receipt = None
        effective_tier = self._effective_tier(mandate)
        if intent.mode == "live" and effective_tier == "live_auto_bounded":
            policy = self._approval_policy_store().current()
            if not policy.allow_live_auto or policy.mode not in {"auto", "rules"}:
                if mandate is not None:
                    store.update_mandate_request(request_key, state="rejected", intent_id=intent.intent_id)
                return {"state": "rejected_by_live_gate", "reason": "live_auto_policy_disabled"}
            approval = policy
            manual_required, approval_reason = needs_approval(
                intent, intent.evidence_strength, policy, config.limits,
            )
            if manual_required:
                if mandate is not None:
                    store.update_mandate_request(request_key, state="rejected", intent_id=intent.intent_id)
                return {"state": "rejected_by_live_gate", "reason": approval_reason}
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
                if mandate is not None:
                    store.update_mandate_request(request_key, state="rejected", intent_id=intent.intent_id)
                audit.append("live_auto_authorization_denied", {
                    "reason": exc.code, "policy_hash": policy.hash(),
                    "mandate_id": mandate.mandate_id if mandate else None,
                    "client": self.operator_client,
                }, intent_id=intent.intent_id)
                return {
                    "state": "rejected_by_live_gate", "reason": exc.code,
                    "intent_id": intent.intent_id, "ticker": intent.ticker,
                    "side": intent.side.value, "quantity": intent.qty,
                }
            live_receipt = replace(live_receipt, policy_hash=policy.hash())
            audit.append("live_auto_authorized", {
                "evaluation_fingerprint": live_receipt.evaluation_fingerprint,
                "protection_mode": live_receipt.protection_mode,
                "checked_at": live_receipt.checked_at,
                "policy_hash": policy.hash(),
                "mandate_id": mandate.mandate_id if mandate else None,
                "client": self.operator_client,
            }, intent_id=intent.intent_id)

        try:
            self._assert_operator_session_lease()
        except PermissionError:
            if mandate is not None:
                store.update_mandate_request(
                    request_key, state="rejected", intent_id=intent.intent_id,
                )
            raise

        from tradingagents.execution.runner import submit_prepared_intent

        try:
            outcome = submit_prepared_intent(
                intent, config, self.broker, store, audit,
                approval=approval, live_enabled=(intent.mode == "live"), live_authorization=live_receipt,
                authorization_check=authorization_check,
                lock_wait_callback=lock_wait_callback,
            )
        except Exception as exc:
            if mandate is not None:
                state = (
                    "rejected" if isinstance(exc, PermissionError)
                    and str(exc) in {
                        "operator_session_lease_lost", "fast_loop_activation_stale",
                        "cancellation_not_confirmed",
                    } else "unknown"
                )
                store.update_mandate_request(request_key, state=state, intent_id=intent.intent_id)
            raise
        state = outcome.state.value if outcome.state is not None else "unknown"
        if mandate is not None:
            stored_state = {
                "pending_approval": "pending_approval",
                "submitted": "submitted",
                "unknown": "unknown",
                "rejected_by_gate": "rejected",
                "failed": "rejected",
            }.get(state, "unknown")
            store.update_mandate_request(
                request_key, state=stored_state,
                intent_id=outcome.intent.intent_id if outcome.intent else intent.intent_id,
            )
            audit.append("agent_order_result", {
                "mandate_id": mandate.mandate_id,
                "mandate_revision": mandate.revision,
                "client": self.operator_client,
                "client_request_id": client_request_id,
                "decision_id": decision_id,
                "state": state,
                "reason": outcome.reason,
                "verified_order_id": None,
            }, intent_id=intent.intent_id)
        return {
            "state": state,
            "reason": outcome.reason,
            "intent_id": outcome.intent.intent_id if outcome.intent else intent.intent_id,
            "client_order_id": outcome.intent.client_order_id if outcome.intent else intent.client_order_id,
            "ticker": intent.ticker,
            "side": intent.side.value,
            "requested_quantity": request.get("quantity"),
            "approved_quantity": outcome.intent.qty if outcome.intent else 0,
            "quantity": outcome.intent.qty if outcome.intent else intent.qty,
            "order_type": intent.order_type,
            "price_bound": intent.limit_price,
            "reference_price": intent.reference_price,
            "mandate_id": mandate.mandate_id if mandate else None,
            "client": self.operator_client,
            "client_request_id": client_request_id,
            "decision_id": decision_id,
            "approval": (
                "live_auto_authorized; the final order gate rechecks risk and current broker state."
                if live_receipt is not None
                else ("Use `tradingagents exec shadow approve <intent_id>`; shadow dispatch rechecks risk."
                      if account_scope.startswith("shadow:") else
                      "Use `tradingagents exec queue approve <intent_id>`; the daemon rechecks risk before sending.")
            ),
        }
