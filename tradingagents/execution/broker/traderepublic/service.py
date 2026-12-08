"""Shared read, analysis, and approval-queue operations for Trade Republic.

Every order request is only staged through the ordinary execution runner. Live
orders remain pending until an operator approves their exact intent in the
execution queue; this module has no direct approval or bypass operation.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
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
from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider
from tradingagents.execution.config import ExecutionConfig, load_execution_config
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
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
                 max_candle_age_seconds: float = 7 * 86400):
        self.broker = broker or TradeRepublicBroker()
        self.config = config
        self.store = store
        self.audit = audit
        self.max_candle_age_seconds = max_candle_age_seconds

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

    def _runtime(self):
        if self.config is None:
            self.config = load_execution_config(execution_home() / "execution.yaml")
        if self.store is None:
            self.store = ExecutionStore(execution_home() / "state.db")
        if self.audit is None:
            self.audit = AuditLog(self.store)
        return self.config, self.store, self.audit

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
        from tradingagents.execution.runner import submit_prepared_intent

        outcome = submit_prepared_intent(
            intent, config, self.broker, store, audit,
            approval=ApprovalPolicy(mode="manual"), live_enabled=True,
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
            "approval": "Use `tradingagents exec queue approve <intent_id>`; the daemon rechecks risk before sending.",
        }
