import asyncio
import time
from datetime import datetime, timedelta, timezone

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.models import Candle, InstrumentIdentity
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.config import ExecutionConfig, HardLimits
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore


class ServiceClient:
    async def cash(self):
        return {"total": {"amount": 1000, "currency": "EUR"},
                "available": {"amount": 1000, "currency": "EUR"}}

    async def portfolio(self):
        return {"items": []}

    async def orders(self, terminated=False):
        return {"items": []}

    async def instrument(self, isin):
        return {"isin": isin, "exchangeId": "LSX", "tickerSymbol": "SAP",
                "currency": "USD" if isin.startswith("US") else "EUR"}

    async def ticker(self, isin, exchange_id=None):
        stamp = time.time()
        return {
            "bid": {"price": 99.9, "time": stamp},
            "ask": {"price": 100.1, "time": stamp},
            "last": {"price": 100, "time": stamp},
        }


class ServiceBroker(FakeBroker):
    def _run(self, action):
        return asyncio.run(action(ServiceClient()))


class CancelClient(ServiceClient):
    def __init__(self, broker):
        self.broker = broker

    async def orders(self, terminated=False):
        if self.broker.cancel_status == "open":
            return {"items": [] if terminated else [self.broker.cancel_order_row]}
        return {"items": [self.broker.cancel_order_row] if terminated else []}


class CancelServiceBroker(ServiceBroker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cancel_status = "open"
        self.cancel_calls = []
        self.cancel_error = None
        self.cancel_order_id = "550e8400-e29b-41d4-a716-446655440000"
        self.cancel_order_row = {
            "orderId": self.cancel_order_id,
            "status": "open",
            "instrument": {
                "isin": "DE0007164600", "exchangeId": "LSX", "tickerSymbol": "SAP",
                "currency": "EUR",
            },
            "side": "buy", "quantity": 2, "filledQuantity": 0,
            "mode": "limit", "limit": 100, "expiry": {"type": "gfd"},
            "clientProcessId": "fixture-process",
        }

    def _run(self, action):
        return asyncio.run(action(CancelClient(self)))

    def cancel(self, order_id):
        self.cancel_calls.append(order_id)
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancel_status = "canceled"
        self.cancel_order_row["status"] = "canceled"


def _config():
    return ExecutionConfig(
        limits=HardLimits(
            allocated_capital=1000,
            max_position_pct=50,
            max_concentration_pct=50,
            max_daily_loss_pct=5,
            max_orders_per_day=10,
            price_band_pct=5,
            max_consecutive_failures=3,
        ),
        universe=["SAP"],
        sizing_mode="table",
        rating_weights={"Buy": 1, "Overweight": 1, "Underweight": 1},
    )


def test_preview_is_read_only_and_returns_quote_provenance(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store)

    preview = service.preview_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=2,
        order_type="limit", limit_price=100,
    )

    assert preview["gate"]["ok"] is True
    assert preview["quote"]["source"] == "trade_republic"
    assert preview["quote"]["currency"] == "EUR"
    assert broker.orders == {}
    assert store.list_by_state(IntentState.PENDING_APPROVAL) == []


def test_five_year_history_uses_max_then_clips_and_reports_coverage():
    instrument = InstrumentIdentity(
        isin="DE0007164600", exchange_id="LSX", ticker="SAP", currency="EUR"
    )
    start = datetime(2014, 12, 1, tzinfo=timezone.utc)
    bars = [
        Candle(timestamp=start + timedelta(days=index), open=100, high=101, low=99,
               close=100, volume=1000)
        for index in range(4383)
    ]
    requested_ranges = []

    class HistoryProvider:
        async def instrument(self, isin, exchange_id=None):
            return instrument

        async def candles(self, isin, range_, exchange_id=None):
            requested_ranges.append(range_)
            return bars

    provider = HistoryProvider()
    service = TradeRepublicService(broker=object(), max_candle_age_seconds=20 * 365 * 86400)
    service._provider_call = lambda callback: asyncio.run(callback(provider))

    result = service.candles("DE0007164600", range_="5y", exchange_id="LSX")
    analysis = service.analyze(
        "DE0007164600", ["close_200_sma"], range_="5y", exchange_id="LSX"
    )

    assert requested_ranges == ["max", "max"]
    assert result["requested_range"] == "5y"
    assert result["first_timestamp"] >= (
        bars[-1].timestamp - timedelta(days=1827)
    ).isoformat()
    assert analysis["requested_range"] == "5y"
    assert analysis["candle_count"] == result["count"]


def test_order_request_queues_manual_approval_without_sending_to_broker(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(
        broker=broker, config=_config(), store=store, audit=AuditLog(store),
    )

    result = service.request_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=2,
        order_type="limit", limit_price=100,
    )

    assert result["state"] == "pending_approval"
    pending = store.list_by_state(IntentState.PENDING_APPROVAL)
    assert len(pending) == 1
    assert pending[0].instrument_isin == "DE0007164600"
    assert pending[0].exchange_id == "LSX"
    assert broker.orders == {}


def test_order_request_refuses_currency_mismatch_before_creating_intent(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store)

    try:
        service.preview_order(
            isin="US0378331005", exchange_id="LSX", side="buy", quantity=1,
            order_type="limit", limit_price=100,
        )
    except ValueError as exc:
        assert "currency" in str(exc).lower()
    else:
        raise AssertionError("order with a non-account currency was accepted")

    assert store.all_intents() == []
    assert broker.orders == {}


def test_cancel_is_audited_before_call_and_reconciles_terminal_state(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    service = TradeRepublicService(broker=broker, config=_config(), store=store, audit=audit)

    result = service.cancel_order(broker.cancel_order_id)

    assert broker.cancel_calls == [broker.cancel_order_id]
    assert result["state"] == "canceled"
    assert result["confirmed"] is True
    events = [event["type"] for event in audit.events()]
    assert events.index("traderepublic_cancel_requested") < events.index("traderepublic_cancel_confirmed")


def test_cancel_refuses_terminal_order_without_sending_cancel(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    broker.cancel_status = "filled"
    broker.cancel_order_row["status"] = "filled"
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store, audit=AuditLog(store))

    try:
        service.cancel_order(broker.cancel_order_id)
    except ValueError as exc:
        assert "not cancellable" in str(exc)
    else:
        raise AssertionError("a terminal order was canceled")

    assert broker.cancel_calls == []


def test_unknown_cancel_is_reconciled_without_retry(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    broker.cancel_error = BrokerUnknownResult("cancel response lost")
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store, audit=AuditLog(store))

    result = service.cancel_order(broker.cancel_order_id)

    assert result["state"] == "cancel_pending"
    assert result["confirmed"] is False
    assert broker.cancel_calls == [broker.cancel_order_id]
