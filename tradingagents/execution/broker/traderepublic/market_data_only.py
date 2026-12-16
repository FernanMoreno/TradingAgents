"""Read-only Trade Republic adapter used by the isolated shadow environment."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any

from tradingagents.execution.broker.traderepublic.client import (
    TradeRepublicClient,
    TradeRepublicSession,
    TRSettings,
    default_session_store,
)
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider
from tradingagents.execution.models import MarketClock

_READ_METHODS = frozenset({
    "exchange_schedule", "history", "instrument", "search", "ticker",
    "watchlist_items", "watchlists",
})


class _ReadOnlyClient:
    """Expose market-data calls only; account, order, and write calls stay absent."""

    def __init__(self, client: Any):
        self._client = client

    def __getattr__(self, name: str):
        if name not in _READ_METHODS:
            raise AttributeError(name)
        return getattr(self._client, name)


def default_shadow_client():
    phone = os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip() or None
    session = TradeRepublicSession(phone, store=default_session_store(), settings=TRSettings())
    if not session.has_session:
        raise ConnectionError("Trade Republic session is unavailable for shadow market data")
    return TradeRepublicClient(session)


class TradeRepublicMarketDataOnly:
    """Run provider reads over a client facade with no account or order methods."""

    def __init__(self, *, client_factory: Callable[[], Any] | None = None,
                 timeout_seconds: float = 25):
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError("market-data timeout must be positive")
        self.client_factory = client_factory or default_shadow_client
        self.timeout_seconds = float(timeout_seconds)

    def run(self, action: Callable[[TradeRepublicProvider], Awaitable[Any]]):
        async def invoke():
            client = self.client_factory()
            try:
                session = getattr(client, "session", None)
                if session is not None and not session.has_session:
                    raise ConnectionError("Trade Republic session is unavailable")
                provider = TradeRepublicProvider(_ReadOnlyClient(client))
                return await asyncio.wait_for(action(provider), timeout=self.timeout_seconds)
            finally:
                closer = getattr(client, "aclose", None)
                if callable(closer):
                    await closer()

        return asyncio.run(invoke())

    def clock(self, exchange_id: str) -> MarketClock:
        result = self.run(lambda provider: provider.market_clock(exchange_id))
        return MarketClock(is_open=result["is_open"], next_close=result.get("next_close"))
