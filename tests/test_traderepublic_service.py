import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.models import (
    Candle,
    InstrumentIdentity,
    QuoteSnapshot,
)
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.config import ExecutionConfig, HardLimits
from tradingagents.execution.mandate import AgentMandate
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


def test_drawdown_preview_does_not_persist_peak_halt_or_audit(tmp_path):
    base = _config()
    config = base.model_copy(update={
        "limits": base.limits.model_copy(update={"max_drawdown_pct": 10}),
    })
    broker = ServiceBroker(cash=1000, equity=850, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    store.observe_equity("fake-paper", "paper", 1000, 10)
    before_state = store.drawdown_state("fake-paper", "paper")
    before_events = audit.events()
    service = TradeRepublicService(broker=broker, config=config, store=store, audit=audit)

    preview = service.preview_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=2,
        order_type="limit", limit_price=100,
    )

    assert preview["gate"]["reason"] == "max_drawdown"
    assert store.drawdown_state("fake-paper", "paper") == before_state
    assert audit.events() == before_events
    assert preview["gate"]["approved_quantity"] == 0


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
    provider_runs = 0

    class HistoryProvider:
        async def instrument(self, isin, exchange_id=None):
            return instrument

        async def candles(self, isin, range_, exchange_id=None):
            requested_ranges.append(range_)
            return bars

    provider = HistoryProvider()
    service = TradeRepublicService(broker=object(), max_candle_age_seconds=20 * 365 * 86400)

    def provider_call(callback):
        nonlocal provider_runs
        provider_runs += 1
        return asyncio.run(callback(provider))

    service._provider_call = provider_call

    result = service.candles("DE0007164600", range_="5y", exchange_id="LSX")
    analysis = service.analyze(
        "DE0007164600", ["close_200_sma"], range_="5y", exchange_id="LSX"
    )

    assert requested_ranges == ["max", "max"]
    assert provider_runs == 2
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


def test_research_bundle_combines_account_favorites_and_candidate_evidence_without_account_key():
    service = TradeRepublicService(broker=object())
    identity = {
        "isin": "US0378331005", "exchange_id": "XNAS", "ticker": "AAPL",
        "name": "Apple Inc.", "currency": "USD", "data_symbol": "AAPL",
    }
    service.account_snapshot = lambda: {
        "account_key": "private-account-key", "available_cash": {"amount": 1000, "currency": "EUR"},
    }
    service.watchlists = lambda: [{"name": "Favorites", "items": [identity]}]
    service.instrument = lambda _isin, _exchange_id=None: identity
    service._quote_for_identity = lambda _identity: {
        "last": {"price": 100}, "observed_at": "2026-01-08T12:00:00Z",
    }
    service._candles_for_identity = lambda *_args, **_kwargs: [
        Candle(timestamp=datetime(2026, 1, 8, 12, tzinfo=timezone.utc), open=99, high=101,
               low=98, close=100, volume=100, source="trade_republic")
    ]
    service._analyze_rows = lambda *_args, **_kwargs: {"indicators": {"rsi": 55.0}}
    service.research_news = lambda **_kwargs: {"items": [], "coverage_gaps": []}
    service.company_context = lambda *_args, **_kwargs: {
        "profile": {"status": "unavailable"}, "company_facts": {"items": []},
        "filings": {"items": []}, "coverage_gaps": [],
    }

    result = service.research_bundle(
        "US0378331005", exchange_id="XNAS", range_="1y", indicators=["rsi"],
        news_query="Apple", news_start_date="2026-01-01", news_end_date="2026-01-08",
    )

    assert result["account_context"]["available_cash"]["amount"] == 1000
    assert "account_key" not in result["account_context"]
    assert result["favorites_context"][0]["items"][0]["isin"] == "US0378331005"
    assert result["candidate"]["instrument"]["isin"] == "US0378331005"
    assert result["candidate"]["indicators"]["indicators"]["rsi"] == 55
    assert len(result["fingerprint"]) == 64


def test_live_research_bundle_compact_mode_reuses_one_identity_and_history(monkeypatch):
    from tradingagents.execution.broker.traderepublic import service as service_module

    identity = InstrumentIdentity(
        isin="DE0007164600", exchange_id="LSX", ticker="SAP", name="SAP SE",
        currency="EUR", data_symbol="SAP",
    )
    now = datetime.now(timezone.utc)
    bars = [
        Candle(timestamp=now - timedelta(days=2 - index), open=100 + index,
               high=102 + index, low=99 + index, close=101 + index,
               volume=1000, source="trade_republic")
        for index in range(3)
    ]

    class Provider:
        identity_calls = 0
        quote_calls = 0
        candle_calls = 0

        async def instrument(self, _isin, _exchange_id=None):
            self.identity_calls += 1
            return identity

        async def quote_for_identity(self, selected_identity):
            self.quote_calls += 1
            assert selected_identity is identity
            return QuoteSnapshot(
                instrument=identity, bid=101, ask=103, last=102, observed_at=now,
            )

        async def candles(self, _isin, _range, _exchange_id=None):
            self.candle_calls += 1
            return bars

    provider = Provider()
    service = TradeRepublicService(broker=object())
    service._provider_call = lambda callback: asyncio.run(callback(provider))
    account_calls = []
    favorite_calls = []
    service.account_snapshot = lambda: account_calls.append(True) or {}
    service.watchlists = lambda: favorite_calls.append(True) or []
    monkeypatch.setattr(
        service_module,
        "build_research_news",
        lambda **_kwargs: {"items": [], "coverage_gaps": []},
    )
    monkeypatch.setattr(
        service_module,
        "build_company_context",
        lambda **_kwargs: {
            "profile": {"status": "unavailable"}, "company_facts": {"items": []},
            "filings": {"items": []}, "coverage_gaps": [],
        },
    )

    result = service.research_bundle(
        identity.isin,
        identity.exchange_id,
        range_="1y",
        indicators=["rsi"],
        include_history=False,
        include_portfolio_context=False,
    )

    assert provider.identity_calls == 1
    assert provider.quote_calls == 1
    assert provider.candle_calls == 1
    assert account_calls == []
    assert favorite_calls == []
    assert result["candidate"]["history"] == []
    assert result["candidate"]["history_included"] is False
    assert result["portfolio_context_included"] is False


def test_cancel_request_is_staged_for_owner_and_preserves_partial_fill(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    broker.cancel_order_row["status"] = "partiallyFilled"
    broker.cancel_order_row["filledQuantity"] = 1
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, store=store, audit=AuditLog(store))

    request = service.request_cancel_order(broker.cancel_order_id)

    assert request["state"] == "pending_approval"
    assert request["filled_quantity"] == 1
    assert request["replacement_allowed"] is False
    assert broker.cancel_calls == []
    assert store.list_pending_cancellation_requests()[0]["request_id"] == request["request_id"]
    still_pending = service.dispatch_cancel_request(request["request_id"])
    assert still_pending["state"] == "pending_approval"
    assert broker.cancel_calls == []


def test_operator_cancel_requires_mandate_decision_and_idempotency_key(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    now = datetime.now(timezone.utc)
    mandate = AgentMandate.model_validate({
        "mandate_id": "mandate-cancel-1", "environment": "paper",
        "account_scope": broker.snapshot().account_key,
        "universe": [{"isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage", "max_orders_per_session": 2, "max_notional_per_session": 500,
        "valid_from": now - timedelta(minutes=1), "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 20, "max_session_minutes": 60,
    })
    store.save_agent_mandate(mandate)
    timestamp = now.isoformat()
    store.append_decision_record("account", broker.snapshot().account_key, "paper", {
        "decision_id": "decision-cancel-1", "as_of": timestamp, "created_at": timestamp,
        "instruments": [{"isin": "DE0007164600", "exchange_id": "LSX"}],
        "action": "buy", "thesis_summary": "Cancel the still-open entry after invalidation.",
        "evidence_refs": [], "order_refs": [], "outcome": "pending",
        "source_fingerprint": "fixture-context",
    })
    service = TradeRepublicService(
        broker=broker, store=store, audit=AuditLog(store), operator_client="codex",
    )

    first = service.request_cancel_order(
        broker.cancel_order_id, mandate_id=mandate.mandate_id,
        decision_id="decision-cancel-1", client_request_id="cancel-request-1",
    )
    replay = service.request_cancel_order(
        broker.cancel_order_id, mandate_id=mandate.mandate_id,
        decision_id="decision-cancel-1", client_request_id="cancel-request-1",
    )

    assert first["state"] == "pending_approval"
    assert first["mandate_id"] == mandate.mandate_id
    assert first["client_request_id"] == "cancel-request-1"
    assert replay["idempotent_replay"] is True
    assert replay["request_id"] == first["request_id"]
    assert broker.cancel_calls == []


def test_mcp_operator_order_without_active_mandate_is_refused(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    service = TradeRepublicService(
        broker=broker, config=_config(), store=ExecutionStore(tmp_path / "state.db"),
        operator_client="opencode",
    )

    with pytest.raises(PermissionError, match="active_mandate_unavailable"):
        service.request_order(
            isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
            order_type="limit", limit_price=100,
        )


def test_record_decision_acknowledges_scoped_review_events_atomically(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    account_key = broker.snapshot().account_key
    observed_at = time.time()
    store.record_review_event(
        account_key=account_key, mode="live", event_id="review-1",
        isin="DE0007164600", exchange_id="LSX", reason="price invalidation",
        observed_at=observed_at, expires_at=observed_at + 60,
    )
    service = TradeRepublicService(broker=broker, store=store)
    service.account_snapshot = lambda: {
        "account_key": account_key, "observed_at": datetime.now(timezone.utc).isoformat(),
        "positions": [],
    }

    result = service.record_decision({
        "decision_id": "decision-review-1", "action": "hold",
        "thesis_summary": "Review the invalidation and preserve capital.",
        "review_event_ids": ["review-1"],
    })

    assert result["acknowledged_event_ids"] == ["review-1"]
    assert store.list_review_events(account_key, "live", now=time.time()) == []
    records = store.list_decision_records(
        "account", account_key, "live", as_of=datetime.now(timezone.utc).isoformat(),
    )
    assert records[0]["review_event_ids"] == ["review-1"]


def test_record_decision_cannot_acknowledge_another_account_event(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    observed_at = time.time()
    store.record_review_event(
        account_key="different-account", mode="live", event_id="review-other",
        isin="DE0007164600", exchange_id="LSX", reason="price invalidation",
        observed_at=observed_at, expires_at=observed_at + 60,
    )
    service = TradeRepublicService(broker=broker, store=store)
    account_key = broker.snapshot().account_key
    service.account_snapshot = lambda: {
        "account_key": account_key, "observed_at": datetime.now(timezone.utc).isoformat(),
        "positions": [],
    }

    with pytest.raises(ValueError, match="review_event_unavailable"):
        service.record_decision({
            "decision_id": "decision-review-other", "action": "hold",
            "thesis_summary": "The event belongs to another account.",
            "review_event_ids": ["review-other"],
        })

    assert store.list_decision_records(
        "account", broker.snapshot().account_key, "live",
        as_of=datetime.now(timezone.utc).isoformat(),
    ) == []


def test_review_event_acknowledgement_rolls_back_as_one_unit(tmp_path):
    broker = ServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    account_key = broker.snapshot().account_key
    observed_at = time.time()
    store.record_review_event(
        account_key=account_key, mode="live", event_id="review-valid",
        isin="DE0007164600", exchange_id="LSX", reason="price invalidation",
        observed_at=observed_at, expires_at=observed_at + 60,
    )
    service = TradeRepublicService(broker=broker, store=store)
    service.account_snapshot = lambda: {
        "account_key": account_key, "observed_at": datetime.now(timezone.utc).isoformat(),
        "positions": [],
    }

    with pytest.raises(ValueError, match="review_event_unavailable"):
        service.record_decision({
            "decision_id": "decision-partial-ack", "action": "hold",
            "thesis_summary": "Do not save a partial event acknowledgement.",
            "review_event_ids": ["review-valid", "review-missing"],
        })

    pending = store.list_review_events(account_key, "live", now=time.time())
    assert [event["event_id"] for event in pending] == ["review-valid"]
    assert store.list_decision_records(
        "account", account_key, "live", as_of=datetime.now(timezone.utc).isoformat(),
    ) == []


def test_cancel_request_rejects_terminal_order_without_dispatch(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    broker.cancel_status = "filled"
    broker.cancel_order_row["status"] = "filled"
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, store=store, audit=AuditLog(store))

    result = service.request_cancel_order(broker.cancel_order_id)

    assert result["state"] == "rejected"
    assert result["reason"] == "order_not_cancellable"
    assert broker.cancel_calls == []
    assert store.list_pending_cancellation_requests() == []


def test_unknown_cancel_dispatch_is_reconciled_once_and_blocks_replacement(tmp_path, monkeypatch):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    broker.cancel_error = BrokerUnknownResult("cancel response lost")
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store, audit=AuditLog(store))
    request = service.request_cancel_order(broker.cancel_order_id)
    store.decide_cancellation_request(request["request_id"], "approve", actor="owner")

    first = service.dispatch_cancel_request(request["request_id"])
    second = service.dispatch_cancel_request(request["request_id"])

    assert first["state"] in {"cancel_pending", "unknown"}
    assert second["state"] == first["state"]
    assert broker.cancel_calls == [broker.cancel_order_id]

    service.preview_order = lambda **_kwargs: pytest.fail("replacement must wait for confirmed cancellation")
    with pytest.raises(ValueError, match="cancellation_not_confirmed"):
        service.request_order(
            isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
            order_type="limit", limit_price=100,
        )


def test_approved_cancellation_refuses_dispatch_after_account_scope_changes(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, store=store, audit=AuditLog(store))
    request = service.request_cancel_order(broker.cancel_order_id)
    store.decide_cancellation_request(request["request_id"], "approve", actor="owner")
    broker.account_key = "another-account"

    result = service.dispatch_cancel_request(request["request_id"])

    assert result["state"] == "unknown"
    assert result["reason"] == "account_scope_changed"
    assert broker.cancel_calls == []


def test_expired_cancellation_still_blocks_replacement_and_can_be_requeued(tmp_path):
    broker = CancelServiceBroker(cash=1000, equity=1000, market_open=True)
    store = ExecutionStore(tmp_path / "state.db")
    service = TradeRepublicService(broker=broker, config=_config(), store=store, audit=AuditLog(store))
    first = service.request_cancel_order(broker.cancel_order_id)
    ok, reason = store.decide_cancellation_request(
        first["request_id"], "approve", actor="owner",
        now=datetime.fromisoformat(first["expires_at"]).timestamp() + 1,
    )
    assert not ok and reason == "expired"

    with pytest.raises(ValueError, match="cancellation_not_confirmed"):
        service.request_order(
            isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
            order_type="limit", limit_price=100,
        )

    renewed = service.request_cancel_order(broker.cancel_order_id)

    assert renewed["state"] == "pending_approval"
    assert renewed["request_id"] != first["request_id"]
    assert store.get_cancellation_request(first["request_id"])["state"] == "superseded"
    assert broker.cancel_calls == []
