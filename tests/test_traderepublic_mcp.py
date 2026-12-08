import asyncio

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

    def orders(self, **kwargs):
        return []

    def preview_order(self, **kwargs):
        return {"gate": {"ok": True}}

    def request_order(self, **kwargs):
        return {"state": "pending_approval", "intent_id": "intent-test"}


def test_mcp_exposes_reads_preview_and_approval_queue_without_approval_or_cancel_tools():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        names = {tool.name for tool in tools}
        assert names == {
            "tr_account_snapshot", "tr_watchlists", "tr_search", "tr_instrument",
            "tr_quote", "tr_candles", "tr_analyze", "tr_orders",
            "tr_preview_order", "tr_request_order", "tr_research_news",
            "tr_company_context",
        }
        by_name = {tool.name: tool for tool in tools}
        assert by_name["tr_account_snapshot"].annotations.readOnlyHint is True
        assert by_name["tr_research_news"].annotations.readOnlyHint is True
        assert by_name["tr_company_context"].annotations.readOnlyHint is True
        assert by_name["tr_request_order"].annotations.readOnlyHint is False
        news = await server.call_tool("tr_research_news", {
            "query": "SAP earnings", "start_date": "2026-01-01",
            "end_date": "2026-01-31", "limit": 5,
        })
        context = await server.call_tool("tr_company_context", {
            "isin": "DE0007164600", "exchange_id": "LSX",
        })
        result = await server.call_tool("tr_request_order", {
            "isin": "DE0007164600", "exchange_id": "LSX", "side": "buy",
            "quantity": 1, "order_type": "limit", "limit_price": 100,
        })
        return result, news, context

    result, news, context = asyncio.run(scenario())
    assert "intent-test" in str(result)
    assert "pending_approval" in str(result)
    assert "available" in str(news)
    assert "DE0007164600" in str(context)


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
