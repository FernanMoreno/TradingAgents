import asyncio
import time
from datetime import datetime, timezone

import pytest

from tradingagents.execution.broker.port import BrokerError
from tradingagents.execution.broker.traderepublic.shadow import (
    PersistentShadowQuoteStream,
    ShadowTradeRepublicBroker,
)
from tradingagents.execution.evaluation import (
    build_shadow_decision_results,
    build_shadow_execution_ledger,
    store_shadow_decision_results,
)
from tradingagents.execution.models import MarketClock, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore

_ISIN = "US0378331005"


class _ReadOnlyMarketData:
    def __init__(self, is_open=True):
        self.is_open = is_open

    def clock(self, exchange_id):
        assert exchange_id == "LSX"
        return MarketClock(is_open=self.is_open)


def _intent(*, client_id="client-1", intent_id="intent-1", decision_id=None,
            side=OrderSide.BUY, qty=2, order_type="market", price=120):
    return OrderIntent(
        intent_id=intent_id,
        client_order_id=client_id,
        run_id="run-1",
        ticker="AAPL",
        instrument_isin=_ISIN,
        exchange_id="LSX",
        instrument_currency="EUR",
        trade_date="2026-12-15",
        side=side,
        qty=qty,
        order_type=order_type,
        limit_price=price,
        reference_price=100,
        rating="Buy",
        sizing_source="table",
        mode="paper",
        decision_id=decision_id,
    )


def _broker(tmp_path, *, now, market_data=None, **options):
    return ShadowTradeRepublicBroker(
        store=ExecutionStore(tmp_path / "shadow.db"),
        account_key="shadow:fixture-account",
        initial_cash=1000,
        currency="EUR",
        market_data=market_data or _ReadOnlyMarketData(),
        now=lambda: now[0],
        **options,
    )


def _quote(broker, now, *, bid=99, ask=100, market_open=True, observed_at=None):
    return broker.on_quote(
        isin=_ISIN,
        exchange_id="LSX",
        currency="EUR",
        bid=bid,
        ask=ask,
        last=(bid + ask) / 2,
        observed_at=now[0] if observed_at is None else observed_at,
        market_open=market_open,
    )


def test_market_buy_uses_ask_slippage_and_fee_in_isolated_account(tmp_path):
    now = [1_797_300_000.0]
    market_data = _ReadOnlyMarketData()
    broker = _broker(tmp_path, now=now, market_data=market_data,
                     slippage_bps=100, fee_per_order=2)
    _quote(broker, now)

    order = broker.submit_market(_intent())
    fills = broker.list_verified_fills()
    snapshot = broker.snapshot()

    assert order.status == "filled"
    assert fills[0]["price"] == pytest.approx(101)
    assert fills[0]["fee"] == 2
    assert fills[0]["spread"] == 1
    assert fills[0]["assumptions_version"] == "shadow-fill-v1"
    assert snapshot.cash == pytest.approx(796)
    assert snapshot.positions == {"AAPL": 2}
    assert snapshot.account_mode == "paper"
    assert snapshot.account_key == "shadow:fixture-account"
    assert snapshot.day_pl == pytest.approx(-6)
    assert not hasattr(market_data, "submit_order")
    assert not hasattr(market_data, "cancel_order")


def test_limit_partial_fill_is_idempotent_and_survives_restart(tmp_path):
    now = [1_797_300_000.0]
    broker = _broker(tmp_path, now=now, fee_per_order=1,
                     partial_fill_probability=1, partial_fill_fraction=0.5)
    order = broker.submit_limit(_intent(
        client_id="limit-1", decision_id="decision-partial", qty=4,
        order_type="limit", price=101,
    ))

    first = _quote(broker, now)
    duplicate = _quote(broker, now)
    assert len(first) == 1
    assert duplicate == []
    assert first[0]["quantity"] == 2
    assert first[0]["fee"] == 1
    assert broker.find_order("limit-1").status == "partially_filled"
    assert len(broker.list_verified_fills()) == 1

    now[0] += 1
    second = _quote(broker, now)
    assert len(second) == 1
    assert second[0]["quantity"] == 1
    assert second[0]["fee"] == 0

    restarted = _broker(tmp_path, now=now, partial_fill_probability=1,
                        partial_fill_fraction=0.5)
    assert restarted.find_order("limit-1").filled_qty == 3
    assert len(restarted.list_verified_fills()) == 2
    assert restarted.snapshot().positions == {"AAPL": 3}
    assert order.id == restarted.find_order("limit-1").id
    ledger = build_shadow_execution_ledger(restarted.store, restarted.account_key)
    assert ledger["environment"] == "shadow"
    assert ledger["evidence_class"] == "simulated_execution"
    assert ledger["orders"][0]["verified_filled_quantity"] == 3
    assert ledger["orders"][0]["remaining_quantity"] == 1
    assert ledger["orders"][0]["open_remainder"] == 1
    assert ledger["orders"][0]["fees"] == 1
    assert ledger["portfolio"]["open_exposure"][0]["quantity"] == 3
    assert ledger["portfolio"]["open_exposure"][0]["cost_basis"] == pytest.approx(301)
    created = datetime.fromtimestamp(now[0] - 100, timezone.utc).isoformat().replace("+00:00", "Z")
    decision = {
        "decision_id": "decision-partial",
        "as_of": created,
        "created_at": created,
        "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
        "action": "buy",
        "thesis_summary": "Buy while dated evidence remains valid.",
        "source_fingerprint": "fixture-decision-context",
    }
    broker.store.append_decision_record("account", broker.account_key, "paper", decision)
    results = build_shadow_decision_results(
        ledger, [decision],
        available_as_of=datetime.fromtimestamp(ledger["as_of"], timezone.utc),
    )
    assert results[0]["execution_status"] == "partially_filled"
    assert results[0]["filled_quantity"] == 3
    assert results[0]["open_order_quantity"] == 1
    assert results[0]["fees"] == 1
    assert results[0]["open_exposure"][0]["quantity"] == 3
    stored = store_shadow_decision_results(broker.store, broker.account_key)
    replay = store_shadow_decision_results(broker.store, broker.account_key)
    assert stored["stored_results"] == 1
    assert replay["stored_results"] == 0
    [context_result] = broker.store.list_decision_evaluation_results(
        "account", broker.account_key, "paper", as_of=stored["available_as_of"],
    )
    assert context_result["execution_status"] == "partially_filled"


def test_shadow_ledger_separates_realized_and_open_pnl_by_verified_fills(tmp_path):
    now = [1_797_300_000.0]
    broker = _broker(tmp_path, now=now, fee_per_order=1)
    _quote(broker, now, bid=99, ask=100)
    buy = _intent(client_id="buy-order", intent_id="buy-intent", decision_id="buy-decision")
    broker.submit_market(buy)
    now[0] += 1
    _quote(broker, now, bid=110, ask=111)

    sell = _intent(client_id="sell-order", intent_id="sell-intent", decision_id="sell-decision",
                   side=OrderSide.SELL, qty=1)
    broker.submit_market(sell)
    ledger = build_shadow_execution_ledger(broker.store, broker.account_key)

    assert ledger["portfolio"]["status"] == "complete"
    assert ledger["portfolio"]["realized_pnl"] == pytest.approx(8.5)
    assert ledger["portfolio"]["unrealized_pnl"] == pytest.approx(10.0)
    assert ledger["portfolio"]["fees"] == pytest.approx(2)
    assert ledger["portfolio"]["pnl_attribution"] == "closing_decision"


def test_stale_or_closed_quote_never_fills_and_cancel_is_local(tmp_path):
    now = [1_797_300_000.0]
    broker = _broker(tmp_path, now=now)
    order = broker.submit_limit(_intent(client_id="limit-2", qty=1, order_type="limit", price=101))

    assert _quote(broker, now, market_open=False) == []
    now[0] += 60
    assert _quote(broker, now, observed_at=now[0] - 60) == []
    assert broker.find_order("limit-2").status == "accepted"
    broker.cancel(order.id)
    assert broker.find_order("limit-2").status == "canceled"
    assert broker.list_verified_fills() == []


def test_shadow_namespace_and_listing_currency_are_enforced(tmp_path):
    with pytest.raises(ValueError, match="shadow account key"):
        ShadowTradeRepublicBroker(
            store=ExecutionStore(tmp_path / "invalid.db"),
            account_key="live:fixture-account",
            initial_cash=1000,
            currency="EUR",
            market_data=_ReadOnlyMarketData(),
        )

    now = [1_797_300_000.0]
    broker = _broker(tmp_path, now=now)
    with pytest.raises(BrokerError, match="currency mismatch"):
        broker.submit_market(_intent().model_copy(update={"instrument_currency": "USD"}))


def test_persistent_shadow_stream_subscribes_to_tickers_only(tmp_path):
    class Subscription:
        def __init__(self):
            self.queue = asyncio.Queue()

        async def get(self):
            return await self.queue.get()

    class WebSocket:
        def __init__(self):
            self.payloads = []
            self.subscriptions = []
            self._reader = None

        async def connect(self):
            self._reader = asyncio.get_running_loop().create_future()

        async def subscribe(self, payload):
            self.payloads.append(payload)
            subscription = Subscription()
            self.subscriptions.append(subscription)
            return subscription

        async def close(self):
            if self._reader is not None and not self._reader.done():
                self._reader.set_result(None)

    class Client:
        def __init__(self):
            from types import SimpleNamespace

            self.session = SimpleNamespace(has_session=True)
            self.ws = WebSocket()

        async def account(self):
            raise AssertionError("shadow stream must not read live account")

        async def cash(self):
            raise AssertionError("shadow stream must not read live cash")

        async def orders(self, terminated=False):
            raise AssertionError("shadow stream must not read live orders")

        async def portfolio(self):
            raise AssertionError("shadow stream must not read live portfolio")

        async def aclose(self):
            await self.ws.close()

    async def scenario():
        now = [time.time()]
        broker = _broker(tmp_path, now=now)
        order = broker.submit_limit(_intent(client_id="stream-order", order_type="limit", price=101))
        client = Client()
        stream = PersistentShadowQuoteStream(
            lambda: client,
            broker,
            [{"isin": _ISIN, "exchange_id": "LSX", "ticker": "AAPL", "currency": "EUR"}],
            reconnect_min_seconds=0.01,
            reconnect_max_seconds=0.02,
        )
        await stream.start()
        assert [payload["type"] for payload in client.ws.payloads] == ["ticker"]
        stamp = int(time.time() * 1000)
        await client.ws.subscriptions[0].queue.put({
            "bid": {"price": 99, "time": stamp},
            "ask": {"price": 100, "time": stamp},
            "last": {"price": 100, "time": stamp},
        })
        for _ in range(100):
            if broker.find_order("stream-order").status == "filled":
                break
            await asyncio.sleep(0.01)
        assert broker.find_order("stream-order").status == "filled"
        assert order.id == broker.find_order("stream-order").id
        await stream.close()

    asyncio.run(scenario())


def test_live_evaluation_excludes_shadow_audit_by_default(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.live_authorization import build_live_evaluation_report

    store = ExecutionStore(tmp_path / "evaluation.db")
    audit = AuditLog(store)
    audit.append("decision", {"account_key": "live:account"}, intent_id="live-intent")
    audit.append(
        "decision",
        {"account_key": "shadow:account", "environment": "shadow"},
        intent_id="shadow-intent",
    )
    store.all_intents = lambda: [
        SimpleNamespace(intent_id="live-intent"),
        SimpleNamespace(intent_id="shadow-intent"),
    ]
    captured = []

    def fake_build_report(events, intents, *args, **kwargs):
        captured.append((events, intents))
        return SimpleNamespace(
            metrics={}, criteria=[], by_tag={}, fingerprint="before-labeling", passed=True,
        )

    monkeypatch.setattr("tradingagents.execution.evaluation.build_report", fake_build_report)
    config = SimpleNamespace(limits=object(), go_live=object(), protection=None)

    default_report = build_live_evaluation_report(config, store, lambda symbol: None)
    assert default_report.metrics["evidence_scope"] == "paper"
    assert default_report.metrics["shadow_evidence_included"] is False
    assert [event["intent_id"] for event in captured[-1][0]] == ["live-intent"]
    assert [intent.intent_id for intent in captured[-1][1]] == ["live-intent"]

    shadow_report = build_live_evaluation_report(
        config, store, lambda symbol: None, include_shadow=True,
    )
    assert shadow_report.metrics["evidence_scope"] == "paper_plus_shadow"
    assert shadow_report.metrics["shadow_evidence_included"] is True
    assert [event["intent_id"] for event in captured[-1][0]] == ["live-intent", "shadow-intent"]
    assert [intent.intent_id for intent in captured[-1][1]] == ["live-intent", "shadow-intent"]
