"""MCP service that joins read-only market data to the isolated shadow ledger."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity, OrderSnapshot
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.realtime_stream import PersistentTradeRepublicStream


class _ShadowProvider:
    def __init__(self, market_provider, broker):
        self._market_provider = market_provider
        self._broker = broker

    def __getattr__(self, name):
        if name == "orders_snapshot":
            return self.orders_snapshot
        return getattr(self._market_provider, name)

    async def orders_snapshot(self, *, terminated: bool = False):
        result = []
        for row in self._broker.list_order_records(include_terminated=terminated):
            order, request = row["order"], row["request"]
            instrument = InstrumentIdentity(
                isin=request["isin"], exchange_id=request["exchange_id"],
                ticker=request["ticker"], currency=request["currency"],
                data_symbol=request["ticker"],
            )
            result.append(OrderSnapshot(
                order_id=order["id"], status=order["status"], instrument=instrument,
                side=order["side"], quantity=Decimal(str(order["qty"])),
                filled_quantity=Decimal(str(order.get("filled_qty", 0))),
                order_type=("stop_market" if request["order_type"] == "stop"
                            else request["order_type"]),
                limit_price=(Decimal(str(request["limit_price"]))
                             if request.get("limit_price") is not None else None),
                stop_price=(Decimal(str(request["stop_price"]))
                            if request.get("stop_price") is not None else None),
                expiry=request.get("time_in_force"),
                order_class=order.get("order_class", "simple"),
                parent_order_id=order.get("parent_order_id"),
                client_process_id=order["client_order_id"],
            ))
        return result


class ShadowTradeRepublicService(TradeRepublicService):
    """Keep the shared MCP contract while replacing account/order reads locally."""

    def __init__(self, *, broker, market_data, store, audit, config,
                 operator_tier="stage", operator_client=None, stream_owner=None):
        super().__init__(
            broker=broker, config=config, store=store, audit=audit,
            operator_tier=operator_tier, operator_client=operator_client,
            stream_owner=stream_owner,
        )
        self.market_data = market_data

    def _provider_call(self, callback):
        async def run(provider):
            return await callback(_ShadowProvider(provider, self.broker))

        return self.market_data.run(run)

    def account_snapshot(self) -> dict:
        snapshot = self.broker.snapshot()
        positions = []
        for symbol, quantity in sorted(snapshot.positions.items()):
            identity = (snapshot.position_instruments or {}).get(symbol, {})
            positions.append({
                "symbol": symbol,
                "quantity": quantity,
                "isin": identity.get("isin"),
                "exchange_id": identity.get("exchange_id"),
                "currency": identity.get("currency"),
                "value": (snapshot.position_values or {}).get(symbol),
            })
        return {
            "source": "shadow_ledger",
            "environment": "shadow",
            "account_mode": "paper",
            "account_key": snapshot.account_key,
            "currency": snapshot.currency,
            "cash": snapshot.cash,
            "equity": snapshot.equity if _finite(snapshot.equity) else None,
            "day_pl": snapshot.day_pl if _finite(snapshot.day_pl) else None,
            "market_open": snapshot.market_open,
            "observed_at": snapshot.observed_at,
            "positions": positions,
            "orders": [order.model_dump(mode="json") for order in self.broker.list_orders()],
        }

    def _decision_evaluation_results(self, *, store, account_key: str, account_mode: str,
                                     as_of: datetime, records: list[dict]) -> list[dict]:
        return super()._decision_evaluation_results(
            store=store, account_key=account_key, account_mode=account_mode,
            as_of=as_of, records=records,
        )

    def orders(self, *, include_terminated: bool = False) -> list[dict]:
        return [
            order.model_dump(mode="json")
            for order in self.broker.list_orders(include_terminated=include_terminated)
        ]

    def cancel_order(self, order_id: str) -> dict:
        order = next((item for item in self.broker.list_orders(include_terminated=True)
                      if item.id == order_id), None)
        if order is None:
            raise ValueError("shadow order was not found")
        if order.status not in {"new", "accepted", "open", "partially_filled"}:
            return {
                "state": "filled" if order.status == "filled" else order.status,
                "status_after": order.status,
                "confirmed": order.status == "canceled",
                "order_id": order.id,
            }
        self.broker.cancel(order.id)
        current = next(item for item in self.broker.list_orders(include_terminated=True)
                       if item.id == order_id)
        if self.audit is not None:
            self.audit.append("shadow_cancel_confirmed", {
                "environment": "shadow", "order_id": current.id,
                "status_after": current.status,
            })
        return {
            "state": "canceled", "status_after": current.status,
            "confirmed": current.status == "canceled", "order_id": current.id,
            "environment": "shadow",
        }

    def _reconcile_cancel_request(self, request: dict) -> dict:
        from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

        try:
            account_key, mode = TradeRepublicService._cancel_scope(self.broker.snapshot())
        except Exception:
            account_key, mode = None, None
        store = self._decision_store()
        if account_key != request["account_key"] or mode != request["mode"]:
            state, status = "unknown", "unknown"
        else:
            order = next((item for item in self.broker.list_orders(include_terminated=True)
                          if item.id == request["order_id"]), None)
            status = order.status if order is not None else "unknown"
            state = {
                "canceled": "canceled", "filled": "filled", "expired": "expired",
                "rejected": "rejected",
            }.get(status, "cancel_pending" if status in {
                "new", "accepted", "open", "partially_filled",
            } else "unknown")
        store.transition_cancellation_request(
            request["request_id"], {request["state"]}, state,
            status_after=status, reason=None if state == "canceled" else "shadow_status_reconciliation",
        )
        current = store.get_cancellation_request(request["request_id"]) or request
        return self.public_cancellation_request(current)

    async def _on_quote(self, quote: dict[str, Any]) -> None:
        self.broker.on_quote(**quote)

    def _realtime_stream(self):
        if self.stream_owner is None:
            self.stream_owner = PersistentTradeRepublicStream(
                self.market_data.client_factory,
                account_scope=self.broker.account_key,
                market_data_only=True,
                on_quote=self._on_quote,
            )
        return self.stream_owner

    async def market_snapshot(self, listings: list[dict[str, str]] | None = None) -> dict:
        owner = self._realtime_stream()
        await owner.start()
        mandate = self._decision_store().active_agent_mandate(
            self.broker.account_key, "paper",
        )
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
                for item in listings if isinstance(item, dict)
            ):
                raise PermissionError("listing_outside_mandate")
        result = await owner.market_snapshot(listings)
        result["environment"] = "shadow"
        result["source"] = "shadow_market_data_stream"
        result["account"] = None
        result["orders"] = None
        return result

    async def wait_for_trigger(
        self, conditions: list[dict], timeout_seconds: float,
    ) -> dict:
        self._assert_operator_session_lease()
        from tradingagents.traderepublic_triggers import (
            MAX_TRIGGER_WAIT_SECONDS,
            normalize_trigger_conditions,
        )

        normalized = normalize_trigger_conditions(conditions)
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0 or timeout_seconds > MAX_TRIGGER_WAIT_SECONDS):
            raise ValueError("timeout_seconds exceeds the configured server cap")
        owner = self._realtime_stream()
        review_requested = any(item["kind"] == "review_pending" for item in normalized)
        store = self._decision_store() if review_requested else None
        started = time.monotonic()
        if review_requested:
            await owner.start()
            await owner.cache.synchronize_review_events(store.list_review_events(
                self.broker.account_key, "paper", now=time.time(),
            ))
        result = await owner.wait_for_trigger(normalized, timeout_seconds)
        while review_requested and result.get("kind") == "review_pending":
            self._assert_operator_session_lease()
            event_id = result.get("event_id")
            pending = store.list_review_events(self.broker.account_key, "paper", now=time.time())
            if any(event["event_id"] == event_id for event in pending):
                result["environment"] = "shadow"
                return result
            if isinstance(event_id, str):
                await owner.cache.remove_review_events([event_id])
            remaining = float(timeout_seconds) - (time.monotonic() - started)
            if remaining <= 0:
                return {
                    "status": "timeout",
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "environment": "shadow",
                }
            result = await owner.wait_for_trigger(normalized, remaining)
        if result.get("kind") == "review_pending":
            self._assert_operator_session_lease()
        result["environment"] = "shadow"
        return result

    def preview_order(self, **request) -> dict:
        result = super().preview_order(**request)
        result["environment"] = "shadow"
        result["source"] = "shadow_risk_preview"
        return result

    def request_order(self, **request) -> dict:
        result = super().request_order(**request)
        result["environment"] = "shadow"
        return result

    def request_cancel_order(self, order_id: str, **request) -> dict:
        result = super().request_cancel_order(order_id, **request)
        result["environment"] = "shadow"
        return result

    def record_decision(self, record: dict) -> dict:
        result = super().record_decision(record)
        result["environment"] = "shadow"
        return result


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")
