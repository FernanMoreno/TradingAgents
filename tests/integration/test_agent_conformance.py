"""Server-side client parity and shadow approval integration without live writes."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider
from tradingagents.execution.broker.traderepublic.shadow import ShadowTradeRepublicBroker
from tradingagents.execution.broker.traderepublic.shadow_service import (
    ShadowTradeRepublicService,
)
from tradingagents.execution.config import ExecutionConfig, HardLimits
from tradingagents.execution.fast_loop import FastLoopEvaluator
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.models import IntentState, MarketClock
from tradingagents.execution.pending import process_pending
from tradingagents.execution.store import ExecutionStore

_ISIN = "DE0007164600"


class _MarketClient:
    async def instrument(self, isin):
        return {
            "isin": isin, "exchangeId": "LSX", "tickerSymbol": "SAP",
            "currency": "EUR",
        }

    async def ticker(self, isin, exchange_id=None):
        stamp = time.time()
        return {
            "bid": {"price": 99.9, "time": stamp},
            "ask": {"price": 100.1, "time": stamp},
            "last": {"price": 100, "time": stamp},
        }

    async def history(self, isin, range_, exchange_id=None):
        raise AssertionError("conformance test must not request history")

    async def exchange_schedule(self, exchange_id):
        return {"is_open": True, "exchange_id": exchange_id}

    async def aclose(self):
        return None


class _ReadOnlyMarketData:
    client_factory = _MarketClient

    def run(self, action):
        async def invoke():
            return await action(TradeRepublicProvider(_MarketClient()))

        return asyncio.run(invoke())

    def clock(self, exchange_id):
        return MarketClock(is_open=True)


def _config():
    return ExecutionConfig(
        limits=HardLimits(
            allocated_capital=10_000, max_position_pct=20,
            max_concentration_pct=30, max_daily_loss_pct=3,
            max_orders_per_day=10, price_band_pct=5,
            max_consecutive_failures=3,
        ),
        universe=["SAP"], sizing_mode="table",
        rating_weights={"Buy": 1, "Overweight": 1, "Underweight": 1},
        evidence={"enabled": False},
    )


@pytest.mark.integration
@pytest.mark.parametrize("client", ["claude_code", "codex", "opencode"])
def test_each_client_stages_until_local_owner_approval_then_fills_shadow(
    tmp_path, client,
):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    market_data = _ReadOnlyMarketData()
    broker = ShadowTradeRepublicBroker(
        store=store, account_key="shadow:parity-fixture", initial_cash=2000,
        currency="EUR", market_data=market_data,
    )
    quote_at = time.time()
    broker.on_quote(
        isin=_ISIN, exchange_id="LSX", currency="EUR", bid=99.9, ask=100.1,
        last=100, observed_at=quote_at, market_open=True,
    )
    now = datetime.now(timezone.utc)
    mandate = AgentMandate.model_validate({
        "mandate_id": "mandate-shadow-parity",
        "environment": "paper", "account_scope": broker.account_key,
        "universe": [{"isin": _ISIN, "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage", "max_orders_per_session": 3,
        "max_notional_per_session": 1000,
        "valid_from": now - timedelta(minutes=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 10, "max_session_minutes": 10,
    })
    store.save_agent_mandate(mandate)
    service = ShadowTradeRepublicService(
        broker=broker, market_data=market_data, store=store, audit=audit,
        config=_config(), operator_tier="stage", operator_client=client,
    )
    service.record_decision({
        "decision_id": f"decision-{client}",
        "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
        "action": "buy",
        "thesis_summary": "The staged limit remains inside the recorded mandate.",
    })
    with store.read() as connection:
        journal_count_before = connection.execute(
            "SELECT COUNT(*) FROM decision_journal_events",
        ).fetchone()[0]
        result_count_before = connection.execute(
            "SELECT COUNT(*) FROM decision_evaluation_results",
        ).fetchone()[0]
    context = service.decision_context()
    with store.read() as connection:
        journal_count_after = connection.execute(
            "SELECT COUNT(*) FROM decision_journal_events",
        ).fetchone()[0]
        result_count_after = connection.execute(
            "SELECT COUNT(*) FROM decision_evaluation_results",
        ).fetchone()[0]
    assert context["schema_version"] == 2
    assert context["prior_records"][0]["execution_result"]["execution_status"] == "unavailable"
    assert journal_count_after == journal_count_before
    assert result_count_after == result_count_before

    staged = service.request_order(
        isin=_ISIN, exchange_id="LSX", side="buy", quantity=2,
        order_type="limit", limit_price=101,
        client_request_id=f"request-{client}",
        decision_id=f"decision-{client}", mandate_id=mandate.mandate_id,
    )
    intent = store.get_intent(staged["intent_id"])
    assert staged["environment"] == "shadow"
    assert intent.state == IntentState.PENDING_APPROVAL
    assert intent.origin == "shadow_agent"
    assert broker.list_orders() == []

    approved, _reason = store.decide(
        intent.intent_id, "approve", channel="shadow_cli", actor="fixture-owner",
    )
    assert approved is True
    actions = process_pending(
        store, broker, _config(), audit, time.time(),
        include_shadow=True, shadow_account_key=broker.account_key,
    )

    assert actions
    assert store.get_intent(intent.intent_id).state == IntentState.SUBMITTED
    assert len(broker.list_orders()) == 1
    assert broker.list_verified_fills() == []

    broker.on_quote(
        isin=_ISIN, exchange_id="LSX", currency="EUR", bid=100, ask=100.5,
        last=100.2, observed_at=time.time(), market_open=True,
    )
    ledger = broker.list_verified_fills()
    assert len(ledger) == 1
    assert ledger[0]["environment"] == "shadow"
    assert ledger[0]["decision_id"] == f"decision-{client}"


@pytest.mark.integration
def test_armed_fast_loop_stages_once_then_owner_approves_shadow_fill(tmp_path):
    store = ExecutionStore(tmp_path / "fast-loop-state.db")
    audit = AuditLog(store)
    market_data = _ReadOnlyMarketData()
    broker = ShadowTradeRepublicBroker(
        store=store, account_key="shadow:fast-loop-fixture", initial_cash=2000,
        currency="EUR", market_data=market_data,
    )
    broker.on_quote(
        isin=_ISIN, exchange_id="LSX", currency="EUR", bid=99.9, ask=100.1,
        last=100, observed_at=time.time(), market_open=True,
    )
    now = datetime.now(timezone.utc)
    mandate = AgentMandate.model_validate({
        "mandate_id": "mandate-fast-loop-shadow",
        "environment": "paper", "account_scope": broker.account_key,
        "universe": [{"isin": _ISIN, "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage", "max_orders_per_session": 3,
        "max_notional_per_session": 1000,
        "valid_from": now - timedelta(minutes=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 10, "max_session_minutes": 10,
        "playbook": [{
            "isin": _ISIN, "exchange_id": "LSX", "decision_id": "decision-fast-loop",
            "side": "buy", "entry_low": 99, "entry_high": 101,
            "invalidation_price": 95, "stop_buffer": 1,
            "max_quantity": 4, "max_notional": 500,
            "expires_at": now + timedelta(minutes=30),
        }],
    })
    store.save_agent_mandate(mandate)
    service = ShadowTradeRepublicService(
        broker=broker, market_data=market_data, store=store, audit=audit,
        config=_config(), operator_tier="stage",
    )
    service.record_decision({
        "decision_id": "decision-fast-loop",
        "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
        "action": "buy", "thesis_summary": "The owner-armed entry zone is valid.",
    })
    evaluator = FastLoopEvaluator(
        store=store, audit=audit, mandate=mandate, action=service.request_order,
    )

    async def evaluate_entry():
        base = time.time()
        for index in range(1000):
            evaluator.on_quote({
                "isin": _ISIN, "exchange_id": "LSX", "currency": "EUR",
                "bid": 99.9, "ask": 100.1, "last": 100,
                "observed_at": base + index / 100_000, "market_open": True,
            })
        await evaluator.evaluate_latest(force=True, wait_actions=True)

    asyncio.run(evaluate_entry())
    [stage_event] = [
        event for event in audit.events() if event["type"] == "fast_loop_action"
    ]
    intent = store.get_intent(stage_event["intent_id"])
    assert intent is not None
    assert intent.origin == "shadow_agent"
    assert intent.state == IntentState.PENDING_APPROVAL
    assert intent.decision_id == "decision-fast-loop"
    assert broker.list_orders() == []

    approved, _reason = store.decide(
        intent.intent_id, "approve", channel="shadow_cli", actor="fixture-owner",
    )
    assert approved is True
    actions = process_pending(
        store, broker, _config(), audit, time.time(),
        include_shadow=True, shadow_account_key=broker.account_key,
    )
    assert actions
    assert len(broker.list_orders()) == 1
    broker.on_quote(
        isin=_ISIN, exchange_id="LSX", currency="EUR", bid=100, ask=100.0,
        last=100, observed_at=time.time(), market_open=True,
    )
    fills = broker.list_verified_fills()
    assert len(fills) == 1
    assert fills[0]["decision_id"] == "decision-fast-loop"
