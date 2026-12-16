"""Pure closed-set validation shared by live and simulated Trade Republic MCP."""

from __future__ import annotations

import math
from typing import Any

TRIGGER_KINDS = frozenset({
    "price_above", "price_below", "bid_below_stop_buffer", "order_terminal",
    "market_open", "quote_stale", "review_pending",
})
MAX_TRIGGER_WAIT_SECONDS = 20


def _finite_price(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be finite and positive")
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return price


def normalize_trigger_conditions(conditions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate condition data without importing a broker or execution service."""
    if not isinstance(conditions, list) or not conditions or len(conditions) > 32:
        raise ValueError("conditions must contain between 1 and 32 entries")
    normalized = []
    for raw in conditions:
        if not isinstance(raw, dict) or set(raw) - {
            "kind", "isin", "exchange_id", "price", "order_id", "event_id",
        }:
            raise ValueError("trigger condition has unsupported fields")
        kind = raw.get("kind")
        if kind not in TRIGGER_KINDS:
            raise ValueError("trigger kind is unsupported")
        item = {"kind": kind}
        if kind in {"price_above", "price_below", "bid_below_stop_buffer", "quote_stale"}:
            isin, exchange = raw.get("isin"), raw.get("exchange_id")
            if not isinstance(isin, str) or len(isin) != 12 or not isinstance(exchange, str):
                raise ValueError("price trigger requires exact ISIN and exchange id")
            item.update(isin=isin.upper(), exchange_id=exchange.upper())
        if kind in {"price_above", "price_below", "bid_below_stop_buffer"}:
            item["price"] = _finite_price(raw.get("price"), "trigger price")
        if kind == "order_terminal":
            order_id = raw.get("order_id")
            if not isinstance(order_id, str) or not order_id or len(order_id) > 160:
                raise ValueError("order trigger requires an exact order id")
            item["order_id"] = order_id
        if kind == "review_pending" and raw.get("event_id") is not None:
            if not isinstance(raw["event_id"], str) or not raw["event_id"] or len(raw["event_id"]) > 160:
                raise ValueError("review event id is invalid")
            item["event_id"] = raw["event_id"]
        if kind == "market_open":
            exchange = raw.get("exchange_id")
            if not isinstance(exchange, str) or not exchange.strip():
                raise ValueError("market_open trigger requires an exchange id")
            item["exchange_id"] = exchange.strip().upper()
        normalized.append(item)
    return normalized
