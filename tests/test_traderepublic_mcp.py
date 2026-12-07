import asyncio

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
            "tr_preview_order", "tr_request_order",
        }
        by_name = {tool.name: tool for tool in tools}
        assert by_name["tr_account_snapshot"].annotations.readOnlyHint is True
        assert by_name["tr_request_order"].annotations.readOnlyHint is False
        result = await server.call_tool("tr_request_order", {
            "isin": "DE0007164600", "exchange_id": "LSX", "side": "buy",
            "quantity": 1, "order_type": "limit", "limit_price": 100,
        })
        return result

    result = asyncio.run(scenario())
    assert "intent-test" in str(result)
    assert "pending_approval" in str(result)
