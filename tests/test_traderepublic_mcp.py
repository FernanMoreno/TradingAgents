import asyncio
import json

from tradingagents.dataflows.traderepublic_market_data import SUPPORTED_INDICATORS
from tradingagents.traderepublic_mcp_server import create_server


class StubService:
    def account_snapshot(self):
        return {"source": "trade_republic", "positions": []}

    def watchlists(self):
        return []

    def search(self, query, **kwargs):
        return []

    def instrument(self, isin, exchange_id=None):
        return {"isin": isin, "exchange_id": exchange_id}

    def quote(self, isin, exchange_id=None):
        return {"source": "trade_republic", "instrument": {"isin": isin}}

    def candles(self, isin, **kwargs):
        return {"source": "trade_republic", "candles": []}

    def analyze(self, isin, indicators, **kwargs):
        return {"source": "trade_republic", "indicators": {}}

    def research_news(self, **kwargs):
        return {"status": "available", "provider": "fixture", "items": []}

    def company_context(self, isin, exchange_id=None, **kwargs):
        return {"instrument": {"isin": isin, "exchange_id": exchange_id}, "sources": [], **kwargs}

    def research_bundle(self, isin, exchange_id=None, **kwargs):
        return {"candidate": {"instrument": {"isin": isin, "exchange_id": exchange_id}}, **kwargs}

    def orders(self, **kwargs):
        return []

    def preview_order(self, **kwargs):
        return {"gate": {"ok": True}}

    def request_order(self, **kwargs):
        return {"state": "pending_approval", "intent_id": "intent-test"}

    def request_cancel_order(self, order_id):
        return {"state": "pending_approval", "request_id": "cancel-test", "order_id": order_id}

    def decision_context(self, candidate_isins=None):
        return {"candidate_isins": candidate_isins or [], "prior_records": []}

    def record_decision(self, record):
        return {"recorded": True, "decision_id": record["decision_id"]}


def test_mcp_exposes_reads_and_stages_orders_and_cancellations_without_dispatch_tools():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        names = {tool.name for tool in tools}
        assert names == {
            "tr_account_snapshot", "tr_watchlists", "tr_search", "tr_instrument",
            "tr_quote", "tr_candles", "tr_analyze", "tr_orders",
            "tr_preview_order", "tr_request_order", "tr_research_news",
            "tr_company_context", "tr_research_bundle", "tr_decision_context", "tr_record_decision",
            "tr_request_cancel_order",
        }
        by_name = {tool.name: tool for tool in tools}
        assert by_name["tr_account_snapshot"].annotations.readOnlyHint is True
        assert by_name["tr_research_news"].annotations.readOnlyHint is True
        assert by_name["tr_company_context"].annotations.readOnlyHint is True
        assert by_name["tr_research_bundle"].annotations.readOnlyHint is True
        assert by_name["tr_request_order"].annotations.readOnlyHint is False
        assert "allow_live_auto" in by_name["tr_request_order"].description
        assert by_name["tr_request_order"].annotations.destructiveHint is True
        assert by_name["tr_decision_context"].annotations.readOnlyHint is True
        assert by_name["tr_record_decision"].annotations.readOnlyHint is False
        assert by_name["tr_request_cancel_order"].annotations.readOnlyHint is False
        decision_schema = json.dumps(by_name["tr_record_decision"].inputSchema)
        assert "invalidation_conditions" in decision_schema
        assert '"as_of"' not in decision_schema
        assert '"created_at"' not in decision_schema
        assert '"source_fingerprint"' not in decision_schema
        news = await server.call_tool("tr_research_news", {
            "query": "SAP earnings", "start_date": "2026-01-01",
            "end_date": "2026-01-31", "limit": 5,
        })
        context = await server.call_tool("tr_company_context", {
            "isin": "DE0007164600", "exchange_id": "LSX",
        })
        bundle = await server.call_tool("tr_research_bundle", {
            "isin": "DE0007164600", "exchange_id": "LSX",
            "range_": "1y", "indicators": ["rsi"],
        })
        decisions = await server.call_tool("tr_decision_context", {
            "candidate_isins": ["DE0007164600"],
        })
        recorded = await server.call_tool("tr_record_decision", {
            "record": {
                "decision_id": "d-1", "instruments": [], "action": "hold",
                "thesis_summary": "Hold until new dated evidence changes the thesis.",
                "invalidation_conditions": [],
                "evidence_refs": [], "order_refs": [], "outcome": "not_applicable",
            },
        })
        cancellation = await server.call_tool("tr_request_cancel_order", {"order_id": "order-1"})
        result = await server.call_tool("tr_request_order", {
            "isin": "DE0007164600", "exchange_id": "LSX", "side": "buy",
            "quantity": 1, "order_type": "limit", "limit_price": 100,
        })
        return result, news, context, bundle, decisions, recorded, cancellation

    result, news, context, bundle, decisions, recorded, cancellation = asyncio.run(scenario())
    assert "intent-test" in str(result)
    assert "pending_approval" in str(result)
    assert "available" in str(news)
    assert "DE0007164600" in str(context)
    assert "DE0007164600" in str(bundle)
    assert "DE0007164600" in str(decisions)
    assert "d-1" in str(recorded)
    assert "pending_approval" in str(cancellation)


def test_mcp_runs_blocking_service_methods_outside_the_async_tool_loop():
    class LoopSensitiveService(StubService):
        @staticmethod
        def _assert_outside_loop():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            raise RuntimeError("blocking service ran on the MCP event loop")

        def account_snapshot(self):
            self._assert_outside_loop()
            return {"executed_off_loop": True}

        def watchlists(self):
            self._assert_outside_loop()
            return [{"executed_off_loop": True}]

        def research_news(self, **kwargs):
            self._assert_outside_loop()
            return {"executed_off_loop": True}

    server = create_server(LoopSensitiveService())

    async def scenario():
        account = await server.call_tool("tr_account_snapshot", {})
        watchlists = await server.call_tool("tr_watchlists", {})
        news = await server.call_tool("tr_research_news", {
            "query": "market", "start_date": "2026-01-01",
            "end_date": "2026-01-31", "limit": 5,
        })
        assert "executed_off_loop" in str(account)
        assert "executed_off_loop" in str(watchlists)
        assert "executed_off_loop" in str(news)

    asyncio.run(scenario())


def test_analyze_tool_description_lists_supported_indicator_names():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        return next(tool.description for tool in tools if tool.name == "tr_analyze")

    description = asyncio.run(scenario())

    assert "Supported indicator names:" in description
    assert all(name in description for name in SUPPORTED_INDICATORS)
    assert "MFI is returned on a 0–100 scale" in description
    assert "sma_50" not in description


def test_candle_tool_schema_advertises_supported_ranges():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        return next(tool for tool in tools if tool.name == "tr_candles")

    tool = asyncio.run(scenario())

    assert tool.inputSchema["properties"]["range_"]["enum"] == [
        "1d", "5d", "1m", "3m", "1y", "5y", "max",
    ]
