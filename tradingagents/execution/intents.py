"""Turn the Portfolio Manager's structured decision into an order intent.

Only the structured rating drives direction. Size comes from the operator's
table; ``llm_clipped`` may shrink it using the Trader's sizing, never grow it.
"""

from __future__ import annotations

import hashlib
import math
import re

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import BrokerSnapshot, OrderIntent, OrderSide

_PERCENT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%")


def _llm_fraction(trader: dict | None) -> float | None:
    """The Trader's sizing as a fraction of the portfolio, if it states a percentage."""
    text = (trader or {}).get("position_sizing") or ""
    match = _PERCENT.match(str(text))
    return float(match.group(1)) / 100 if match else None


def build_intent(decision: dict | None, trader: dict | None, ticker: str, trade_date: str,
                 run_id: str, config: ExecutionConfig, snapshot: BrokerSnapshot,
                 reference_price: float) -> OrderIntent | None:
    """An intent for an actionable decision, or None when there is nothing to do."""
    if not decision or reference_price <= 0:
        return None
    rating = str(decision.get("rating", ""))
    symbol = ticker.strip().upper()
    held = snapshot.position_qty(symbol)
    limits = config.limits
    band = limits.price_band_pct / 100
    sizing_source = "table"

    if rating in ("Buy", "Overweight"):
        cap = limits.allocated_capital * limits.max_position_pct / 100
        target = cap * config.rating_weights.get(rating, 0.0)
        if config.sizing_mode == "llm_clipped":
            fraction = _llm_fraction(trader)
            if fraction is not None:
                target = min(target, limits.allocated_capital * fraction)
                sizing_source = "llm_clipped"
        qty = math.floor(target / reference_price) - int(held)
        side, limit_price = OrderSide.BUY, reference_price * (1 + band)
    elif rating == "Sell":
        qty, side, limit_price = int(held), OrderSide.SELL, reference_price * (1 - band)
    elif rating == "Underweight":
        qty = math.floor(held * config.rating_weights.get("Underweight", 0.0))
        side, limit_price = OrderSide.SELL, reference_price * (1 - band)
    else:
        return None

    if qty <= 0:
        return None
    # One order per ticker, day and side: a rerun that rates Overweight
    # instead of Buy must find the same order, not send a second one.
    key = f"{run_id}|{symbol}|{trade_date}|{side.value}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:20]
    return OrderIntent(
        intent_id=digest, client_order_id=f"ta-{digest}", run_id=run_id, ticker=symbol,
        trade_date=trade_date, side=side, qty=qty, limit_price=round(limit_price, 2),
        reference_price=reference_price, rating=rating, sizing_source=sizing_source,
        mode=snapshot.account_mode,
    )
