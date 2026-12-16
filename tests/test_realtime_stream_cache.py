import asyncio
import time
from datetime import datetime, timezone

import pytest

from tradingagents.execution.realtime_stream import RealtimeStreamCache
from tradingagents.mcp_errors import McpServiceError

_ISIN = "DE0007164600"


def test_price_trigger_uses_exact_listing_and_repeated_waiters_do_not_consume_it():
    cache = RealtimeStreamCache(account_scope="account-hash")

    async def scenario():
        generation = await cache.begin_generation()
        await cache.set_connected(True)
        await cache.publish_quote(
            isin=_ISIN, exchange_id="LSX", currency="EUR", bid=100, ask=101,
            last=100.5, observed_at=datetime.now(timezone.utc), generation=generation,
        )
        condition = [{
            "kind": "price_above", "isin": _ISIN,
            "exchange_id": "LSX", "price": 101,
        }]
        first, second = await asyncio.gather(
            cache.wait_for_trigger(condition, 1),
            cache.wait_for_trigger(condition, 1),
        )
        snapshot = await cache.market_snapshot([{"isin": _ISIN, "exchange_id": "LSX"}])
        return first, second, snapshot

    first, second, snapshot = asyncio.run(scenario())
    assert first["status"] == second["status"] == "triggered"
    assert first["trigger_id"] != second["trigger_id"]
    assert snapshot["quotes"][0]["exchange_id"] == "LSX"
    assert snapshot["quotes"][0]["fresh"] is True


def test_quote_stale_trigger_fires_after_silence_and_disconnect_fails_closed():
    cache = RealtimeStreamCache(account_scope="account-hash", quote_fresh_seconds=0.01)

    async def scenario():
        generation = await cache.begin_generation()
        await cache.set_connected(True)
        await cache.publish_quote(
            isin=_ISIN, exchange_id="LSX", currency="EUR", bid=10, ask=11,
            last=10.5, observed_at=datetime.now(timezone.utc), generation=generation,
        )
        stale = await cache.wait_for_trigger([{
            "kind": "quote_stale", "isin": _ISIN, "exchange_id": "LSX",
        }], 1)
        await cache.set_connected(False, error_code="disconnected")
        snapshot = await cache.market_snapshot()
        with pytest.raises(McpServiceError):
            await cache.wait_for_trigger([{
                "kind": "price_above", "isin": _ISIN,
                "exchange_id": "LSX", "price": 1,
            }], 1)
        return stale, snapshot

    stale, snapshot = asyncio.run(scenario())
    assert stale["status"] == "triggered"
    assert stale["reason"] == "quote_stale"
    assert snapshot["stream"]["connected"] is False
    assert snapshot["quotes"] == []


@pytest.mark.parametrize("bid,ask", [(0, 1), (2, 1), (float("nan"), 2)])
def test_cache_rejects_invalid_executable_quotes(bid, ask):
    cache = RealtimeStreamCache(account_scope="account-hash")

    async def scenario():
        await cache.begin_generation()
        await cache.publish_quote(
            isin=_ISIN, exchange_id="LSX", currency="EUR", bid=bid, ask=ask,
            last=1, observed_at=datetime.now(timezone.utc),
        )

    with pytest.raises(ValueError):
        asyncio.run(scenario())


def test_trigger_schema_rejects_code_like_or_unscoped_conditions():
    cache = RealtimeStreamCache(account_scope="account-hash")
    with pytest.raises(ValueError):
        cache._normalize_conditions([{"kind": "python", "expression": "__import__('os')"}])
    with pytest.raises(ValueError):
        cache._normalize_conditions([{"kind": "price_above", "isin": _ISIN, "price": 4}])


def test_new_generation_discards_old_baselines_and_rejects_late_frames():
    cache = RealtimeStreamCache(account_scope="account-hash")

    async def scenario():
        first = await cache.begin_generation()
        await cache.set_connected(True)
        await cache.publish_account({"equity": 100}, observed_at=time.time(), generation=first)
        await cache.publish_orders([], observed_at=time.time(), generation=first)
        second = await cache.begin_generation()
        await cache.set_connected(True)
        await cache.publish_account({"equity": 200}, observed_at=time.time(), generation=first)
        await cache.publish_orders([{"id": "old", "status": "filled"}],
                                   observed_at=time.time(), generation=first)
        snapshot = await cache.market_snapshot()
        assert snapshot["stream"]["generation"] == second
        assert snapshot["account"] is None
        assert snapshot["orders"] is None

    asyncio.run(scenario())
