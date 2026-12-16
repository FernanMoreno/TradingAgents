"""Regression cases for a persistent Trade Republic websocket owner."""

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from tradingagents.execution.broker.traderepublic.client import (
    TRSettings,
    TRWebSocket,
    _Subscription,
)
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.realtime_stream import (
    PersistentTradeRepublicStream,
    RealtimeStreamCache,
)
from tradingagents.execution.store import ExecutionStore


def _websocket():
    return TRWebSocket(SimpleNamespace(settings=TRSettings()))


def test_invalid_baseline_does_not_replace_delta_base():
    websocket = _websocket()
    subscription = _Subscription(websocket, "1", {"type": "ticker"})
    websocket._subscriptions[subscription.id] = subscription

    websocket._dispatch('1 A {"price":')

    assert subscription.last is None
    kind, _value = subscription._queue.get_nowait()
    assert kind == "error"


def test_invalid_delta_invalidates_previous_baseline():
    websocket = _websocket()
    subscription = _Subscription(websocket, "1", {"type": "ticker"})
    websocket._subscriptions[subscription.id] = subscription
    websocket._dispatch('1 A {"price":10}')

    websocket._dispatch("1 D !invalid")

    assert subscription.last is None


def test_clean_eof_closes_and_removes_subscriptions():
    websocket = _websocket()
    subscription = _Subscription(websocket, "1", {"type": "ticker"})
    websocket._subscriptions[subscription.id] = subscription

    async def empty_connection():
        if False:
            yield None

    connection = empty_connection()
    websocket._connection = connection
    asyncio.run(websocket._read_loop(connection))

    assert subscription.id not in websocket._subscriptions
    kind, _value = subscription._queue.get_nowait()
    assert kind in {"closed", "error"}


def test_stalled_quote_consumer_keeps_only_a_bounded_latest_window():
    websocket = _websocket()
    subscription = _Subscription(websocket, "1", {"type": "ticker"})
    websocket._subscriptions[subscription.id] = subscription

    for price in range(10_000):
        websocket._dispatch(f'1 A {json.dumps({"price": price})}')

    assert subscription._queue.qsize() <= 32
    assert json.loads(subscription.last)["price"] == 9_999


class _FakeStreamSubscription:
    def __init__(self, payload):
        self.payload = payload
        self.queue = asyncio.Queue()

    async def get(self):
        kind, value = await self.queue.get()
        if kind == "error":
            raise value
        return value

    async def publish(self, value):
        await self.queue.put(("data", value))


class _FakeStreamWebSocket:
    def __init__(self):
        self.subscriptions = {}
        self._reader = None
        self.closed = False

    async def connect(self):
        if self._reader is None:
            self._reader = asyncio.get_running_loop().create_future()

    async def subscribe(self, payload):
        subscription = _FakeStreamSubscription(payload)
        self.subscriptions[payload["type"] if payload["type"] != "ticker" else payload["id"]] = subscription
        return subscription

    async def close(self):
        self.closed = True
        if self._reader is not None and not self._reader.done():
            self._reader.set_result(None)


class _FakeStreamClient:
    def __init__(self):
        self.session = SimpleNamespace(has_session=True)
        self.ws = _FakeStreamWebSocket()
        self.closed = False

    async def account(self):
        return {"securitiesAccountNumber": "account-123"}

    async def instrument(self, isin):
        return {
            "isin": isin,
            "exchangeId": "LSX",
            "tickerSymbol": "FIX",
            "currency": "EUR",
        }

    async def aclose(self):
        self.closed = True
        await self.ws.close()


def test_persistent_owner_subscribes_caches_exact_listing_and_closes():
    async def scenario():
        clients = []

        def client_factory():
            client = _FakeStreamClient()
            clients.append(client)
            return client

        owner = PersistentTradeRepublicStream(
            client_factory,
            account_scope="account-hint",
            reconnect_min_seconds=0.01,
            reconnect_max_seconds=0.02,
        )
        await owner.start()
        client = clients[0]
        assert {"cash", "availableCash", "compactPortfolioByType", "orders"}.issubset(
            client.ws.subscriptions
        )

        for channel, value in {
            "cash": {
                "total": {"amount": "1000", "currency": "EUR"},
                "available": {"amount": "700", "currency": "EUR"},
            },
            "availableCash": {"items": []},
            "compactPortfolioByType": {"items": []},
            "orders": {"items": []},
        }.items():
            await client.ws.subscriptions[channel].publish(value)

        listing = {"isin": "US0378331005", "exchange_id": "LSX"}
        await owner.market_snapshot([listing])
        ticker = client.ws.subscriptions["US0378331005.LSX"]
        stamp = int(time.time() * 1000)
        await ticker.publish({
            "bid": {"price": 199.9, "time": stamp},
            "ask": {"price": 200.1, "time": stamp},
            "last": {"price": 200, "time": stamp},
        })

        snapshot = None
        for _ in range(100):
            snapshot = await owner.market_snapshot([listing])
            if snapshot["quotes"] and snapshot["account"] is not None:
                break
            await asyncio.sleep(0.01)

        assert snapshot["stream"]["connected"] is True
        assert snapshot["quotes"][0]["isin"] == "US0378331005"
        assert snapshot["quotes"][0]["exchange_id"] == "LSX"
        assert snapshot["quotes"][0]["fresh"] is True
        assert snapshot["account"]["fresh"] is True

        await owner.close()
        assert client.closed is True
        assert owner.cache.connected is False

    asyncio.run(scenario())


def test_market_data_only_stream_never_reads_or_subscribes_to_account_or_orders():
    async def scenario():
        class MarketOnlyClient(_FakeStreamClient):
            async def account(self):
                raise AssertionError("shadow stream must not read account identity")

        clients = []

        def client_factory():
            client = MarketOnlyClient()
            clients.append(client)
            return client

        owner = PersistentTradeRepublicStream(
            client_factory, account_scope="shadow:isolated",
            market_data_only=True, reconnect_min_seconds=0.01,
            reconnect_max_seconds=0.02,
        )
        await owner.start()
        client = clients[0]
        listing = {"isin": "US0378331005", "exchange_id": "LSX"}
        await owner.market_snapshot([listing])

        assert set(client.ws.subscriptions) == {"US0378331005.LSX"}
        assert owner.cache.account_scope == "shadow:isolated"
        await owner.close()

    asyncio.run(scenario())


def test_review_trigger_reads_durable_scoped_event_without_consuming_it(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    now = time.time()
    store.record_review_event(
        account_key="account-hash",
        mode="live",
        event_id="review-1",
        isin="US0378331005",
        exchange_id="LSX",
        reason="invalidation crossed",
        observed_at=now,
        expires_at=now + 60,
    )
    cache = RealtimeStreamCache(account_scope="account-hash")

    class _Owner:
        async def start(self):
            await cache.begin_generation()
            await cache.set_connected(True)

        async def wait_for_trigger(self, conditions, timeout_seconds):
            return await cache.wait_for_trigger(conditions, timeout_seconds)

    service = TradeRepublicService(store=store)
    owner = _Owner()
    owner.cache = cache
    service._realtime_stream = lambda: owner
    condition = [{"kind": "review_pending", "event_id": "review-1"}]

    first = asyncio.run(service.wait_for_trigger(condition, 1))
    second = asyncio.run(service.wait_for_trigger(condition, 1))

    assert first["status"] == second["status"] == "triggered"
    assert first["event_id"] == "review-1"
    assert first["isin"] == "US0378331005"
    assert first["reason"] == "invalidation crossed"
    assert len(store.list_review_events("account-hash", "live", now=now)) == 1


def test_review_trigger_cache_drops_event_after_atomic_decision_ack(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    now = time.time()
    store.record_review_event(
        account_key="account-hash", mode="live", event_id="review-ack",
        isin="US0378331005", exchange_id="LSX", reason="invalidation crossed",
        observed_at=now, expires_at=now + 60,
    )
    cache = RealtimeStreamCache(account_scope="account-hash")

    class _Owner:
        started = False

        async def start(self):
            if not self.started:
                await cache.begin_generation()
                await cache.set_connected(True)
                self.started = True

        async def wait_for_trigger(self, conditions, timeout_seconds):
            return await cache.wait_for_trigger(conditions, timeout_seconds)

    owner = _Owner()
    owner.cache = cache
    service = TradeRepublicService(store=store)
    service._realtime_stream = lambda: owner
    condition = [{"kind": "review_pending", "event_id": "review-ack"}]

    async def scenario():
        first = await service.wait_for_trigger(condition, 1)
        stamp = datetime.now(timezone.utc).isoformat()
        store.append_decision_record("account", "account-hash", "live", {
            "decision_id": "decision-review-ack", "as_of": stamp, "created_at": stamp,
            "review_event_ids": ["review-ack"],
        })
        second = await service.wait_for_trigger(condition, 0.01)
        return first, second

    first, second = asyncio.run(scenario())

    assert first["status"] == "triggered"
    assert second["status"] == "timeout"
    assert store.list_review_events("account-hash", "live", now=time.time()) == []
