"""Research adapters must stay read-only and keep credentials out of evidence."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.mandate import AgentMandate


class ResearchClient:
    def __init__(self):
        self.instrument_reads = 0
        self.session_secret_reads = 0
        self._session_secret = "session_secret_should_never_be_serialized"

    @property
    def session_secret(self):
        self.session_secret_reads += 1
        return self._session_secret

    async def instrument(self, isin):
        self.instrument_reads += 1
        return {
            "isin": isin,
            "exchangeId": "LSX",
            "tickerSymbol": "SAP",
            "shortName": "SAP SE",
            "currency": "EUR",
        }


class ResearchBroker:
    def __init__(self):
        self.client = ResearchClient()
        self.dispatch_calls = []

    def _run(self, action):
        return asyncio.run(action(self.client))

    def submit_limit(self, *args, **kwargs):
        self.dispatch_calls.append((args, kwargs))
        raise AssertionError("research must not submit orders")

    def cancel(self, *args, **kwargs):
        self.dispatch_calls.append((args, kwargs))
        raise AssertionError("research must not cancel orders")


def test_research_reads_exact_identity_without_session_or_order_access(monkeypatch):
    from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

    monkeypatch.setattr(
        "tradingagents.dataflows.yfinance_news.search_news_items", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(
        "tradingagents.dataflows.yfinance_news.fetch_news_items", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(
        "tradingagents.dataflows.y_finance.get_fundamentals", lambda *_args, **_kwargs: "DATA_UNAVAILABLE"
    )
    monkeypatch.setattr(
        "tradingagents.dataflows.alpha_vantage_news.get_news",
        lambda *_args, **_kwargs: json.dumps({"feed": []}),
    )
    for method in ("get_fundamentals", "get_balance_sheet", "get_income_statement", "get_cashflow"):
        monkeypatch.setattr(
            f"tradingagents.dataflows.alpha_vantage_fundamentals.{method}",
            lambda *_args, **_kwargs: "DATA_UNAVAILABLE",
        )
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar.fetch_8k_items", lambda *_args: [])
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar.fetch_company_facts", lambda *_args: [])

    broker = ResearchBroker()
    service = TradeRepublicService(broker=broker)
    news = service.research_news(
        query="SAP", start_date="2026-01-01", end_date="2026-01-08",
        isin="DE0007164600", exchange_id="LSX",
    )
    company = service.company_context("DE0007164600", "LSX", as_of="2026-01-08")
    serialized = json.dumps({"news": news, "company": company}, ensure_ascii=False)

    assert broker.client.instrument_reads == 2
    assert broker.client.session_secret_reads == 0
    assert broker.dispatch_calls == []
    assert "session_secret" not in serialized
    assert "secret_should_never" not in serialized
    assert news["items"] == []
    assert company["instrument"]["isin"] == "DE0007164600"


def test_shared_cancel_tool_only_stages_live_request_and_has_no_approval_escape(tmp_path):
    from types import SimpleNamespace

    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.store import ExecutionStore
    from tradingagents.traderepublic_mcp_server import create_server

    class Client:
        async def orders(self, terminated=False):
            if terminated:
                return {"items": []}
            return {"items": [{
                "orderId": "live-order-1",
                "status": "partiallyFilled",
                "instrument": {
                    "isin": "DE0007164600", "exchangeId": "LSX", "tickerSymbol": "SAP",
                    "currency": "EUR",
                },
                "side": "buy", "quantity": 2, "filledQuantity": 1,
                "orderType": "limit", "limit": 100, "expiry": {"type": "gfd"},
            }]}

    class Broker:
        def __init__(self):
            self.cancel_calls = []

        def _run(self, action):
            return asyncio.run(action(Client()))

        def snapshot(self):
            return SimpleNamespace(account_key="live-account-hash", account_mode="live")

        def cancel(self, order_id):
            self.cancel_calls.append(order_id)
            raise AssertionError("the MCP request must not dispatch cancellation")

    broker = Broker()
    store = ExecutionStore(tmp_path / "state.db")
    now = datetime.now(timezone.utc)
    mandate = AgentMandate.model_validate({
        "mandate_id": "mandate-cancel-mcp", "environment": "live",
        "account_scope": "live-account-hash",
        "universe": [{"isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage", "max_orders_per_session": 2, "max_notional_per_session": 500,
        "valid_from": now - timedelta(minutes=1), "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 20, "max_session_minutes": 60,
    })
    store.save_agent_mandate(mandate)
    timestamp = now.isoformat()
    store.append_decision_record("account", "live-account-hash", "live", {
        "decision_id": "decision-cancel-mcp", "as_of": timestamp, "created_at": timestamp,
        "instruments": [{"isin": "DE0007164600", "exchange_id": "LSX"}],
        "action": "buy", "thesis_summary": "Cancel after thesis invalidation.",
        "evidence_refs": [], "order_refs": [], "outcome": "pending",
        "source_fingerprint": "fixture-context",
    })
    service = TradeRepublicService(broker=broker, store=store, audit=AuditLog(store))
    server = create_server(service, operator_client="codex")

    async def inspect():
        tools = await server.list_tools()
        names = {tool.name for tool in tools}
        response = await server.call_tool(
            "tr_request_cancel_order", {
                "order_id": "live-order-1", "mandate_id": mandate.mandate_id,
                "decision_id": "decision-cancel-mcp", "client_request_id": "cancel-mcp-1",
            },
        )
        return names, response

    names, (_content, result) = asyncio.run(inspect())

    assert "tr_request_cancel_order" in names
    assert not {"tr_approve_cancel_order", "tr_dispatch_cancel_order", "tr_cancel_order"} & names
    assert result["state"] == "pending_approval"
    assert result["filled_quantity"] == 1
    assert "account_key" not in result and "nonce" not in result
    assert broker.cancel_calls == []
