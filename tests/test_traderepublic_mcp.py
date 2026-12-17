import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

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

    def request_cancel_order(self, order_id, **_kwargs):
        return {"state": "pending_approval", "request_id": "cancel-test", "order_id": order_id}

    def decision_context(self, candidate_isins=None, **_kwargs):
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
            "tr_request_cancel_order", "tr_market_snapshot", "tr_wait_for_trigger",
        }
        by_name = {tool.name: tool for tool in tools}
        assert by_name["tr_account_snapshot"].annotations.readOnlyHint is True
        assert by_name["tr_research_news"].annotations.readOnlyHint is True
        assert by_name["tr_company_context"].annotations.readOnlyHint is True
        assert by_name["tr_research_bundle"].annotations.readOnlyHint is True
        bundle_schema = by_name["tr_research_bundle"].inputSchema
        assert "include_history" in bundle_schema["properties"]
        assert "include_portfolio_context" in bundle_schema["properties"]
        assert by_name["tr_request_order"].annotations.readOnlyHint is False
        assert "allow_live_auto" in by_name["tr_request_order"].description
        assert by_name["tr_request_order"].annotations.destructiveHint is True
        assert by_name["tr_decision_context"].annotations.readOnlyHint is True
        assert by_name["tr_record_decision"].annotations.readOnlyHint is False
        assert by_name["tr_request_cancel_order"].annotations.readOnlyHint is False
        cancel_schema = by_name["tr_request_cancel_order"].inputSchema
        assert {"client_request_id", "decision_id", "mandate_id"} <= set(
            cancel_schema["properties"]
        )
        assert by_name["tr_market_snapshot"].annotations.readOnlyHint is True
        assert by_name["tr_wait_for_trigger"].annotations.readOnlyHint is True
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
                "evidence_refs": [],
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


def test_mcp_account_snapshot_preserves_additive_valuation_provenance():
    class ValuationService(StubService):
        def account_snapshot(self):
            return {
                "source": "trade_republic",
                "equity_is_estimated": True,
                "positions": [{
                    "current_value_source": "fresh_listing_quote",
                    "current_value_observed_at": "2026-12-17T00:00:00Z",
                    "instrument": {"listing_currency": "EUR"},
                }],
            }

    server = create_server(ValuationService())

    async def scenario():
        _, payload = await server.call_tool("tr_account_snapshot", {})
        assert payload["equity_is_estimated"] is True
        assert payload["positions"][0]["current_value_source"] == "fresh_listing_quote"
        assert payload["positions"][0]["current_value_observed_at"] == "2026-12-17T00:00:00Z"
        assert payload["positions"][0]["instrument"]["listing_currency"] == "EUR"

    asyncio.run(scenario())


def test_search_mcp_schema_lists_supported_asset_filters_and_etf_mapping():
    server = create_server(StubService())

    async def inspect():
        tools = {tool.name: tool for tool in await server.list_tools()}
        search = tools["tr_search"]
        asset_type = search.inputSchema["properties"]["asset_type"]
        assert asset_type["enum"] == ["stock", "fund", "derivative", "crypto", "bond"]
        assert "ETF" in search.description
        assert "fund" in search.description

    asyncio.run(inspect())


def test_decision_record_schema_and_description_expose_summary_bound():
    server = create_server(StubService())

    async def inspect():
        tools = {tool.name: tool for tool in await server.list_tools()}
        record = tools["tr_record_decision"]
        summary = record.inputSchema["$defs"]["DecisionRecordInput"]["properties"]["thesis_summary"]
        assert summary["maxLength"] == 4000
        assert "4,000" in record.description or "4000" in record.description
        assert "non-empty" in record.description
        assert "non-empty fingerprint" in record.description

    asyncio.run(inspect())


def test_mcp_record_decision_joins_known_summary_continuation():
    service = StubService()
    recorded = {}

    def capture_record(record):
        recorded.update(record)
        return {"recorded": True, "decision_id": record["decision_id"]}

    service.record_decision = capture_record
    server = create_server(service)

    async def call():
        return await server.call_tool("tr_record_decision", {
            "record": {
                "decision_id": "continued-mcp-record",
                "instruments": [],
                "action": "hold",
                "thesis_summary": "Primary thesis.",
                "thesis_summary2": "Continuation of thesis.",
                "invalidation_conditions": [],
                "evidence_refs": [],
            },
        })

    result = asyncio.run(call())
    assert result[1]["recorded"] is True
    assert recorded["thesis_summary"] == "Primary thesis.\nContinuation of thesis."
    assert "thesis_summary2" not in recorded


def test_order_tools_publish_positive_whole_unit_quantity_contract():
    server = create_server(StubService())

    async def inspect():
        tools = {tool.name: tool for tool in await server.list_tools()}
        for name in ("tr_preview_order", "tr_request_order"):
            quantity = tools[name].inputSchema["properties"]["quantity"]
            assert quantity["type"] == "integer"
            assert quantity["minimum"] == 1
            assert "whole number of instrument units" in quantity["description"]

    asyncio.run(inspect())


def test_order_tools_reject_boolean_and_fractional_quantities_at_runtime():
    service = StubService()
    calls = []

    def record_order(**kwargs):
        calls.append(kwargs)
        return {"received_quantity": kwargs["quantity"]}

    service.preview_order = record_order
    service.request_order = record_order
    server = create_server(service)

    async def inspect():
        for name in ("tr_preview_order", "tr_request_order"):
            for quantity in (True, 1.5):
                with pytest.raises(ToolError):
                    await server.call_tool(name, {
                        "isin": "DE0007164600", "side": "buy", "quantity": quantity,
                    })
        assert calls == []
        for name in ("tr_preview_order", "tr_request_order"):
            result = await server.call_tool(name, {
                "isin": "DE0007164600", "side": "buy", "quantity": 1.0,
            })
            assert result[1]["received_quantity"] == 1
            assert type(result[1]["received_quantity"]) is int

    asyncio.run(inspect())


def test_analyze_tool_description_lists_supported_indicator_names():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        return next(tool.description for tool in tools if tool.name == "tr_analyze")

    description = asyncio.run(scenario())

    assert "Supported indicator names:" in description


def test_mcp_errors_are_typed_and_secret_safe():
    class FailedService(StubService):
        def account_snapshot(self):
            raise RuntimeError("credential=secret-marker broker-body=private")

    server = create_server(FailedService())

    async def call():
        with pytest.raises(ToolError) as caught:
            await server.call_tool("tr_account_snapshot", {})
        return str(caught.value)

    message = asyncio.run(call())
    assert "tr_error:v1:internal_error:" in message
    assert "correlation ID" in message
    assert "secret-marker" not in message
    assert "private" not in message


def test_operator_tiers_match_manifest_and_analyze_hides_request_tools():
    from tradingagents.evaluation.operator_manifest import load_operator_manifest

    manifest_path = __import__("pathlib").Path(__file__).resolve().parents[1] / "docs" / "tr-operator-manifest.json"
    checked_in = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = load_operator_manifest()
    assert checked_in == manifest

    async def names(server):
        return {tool.name for tool in await server.list_tools()}

    assert asyncio.run(names(create_server(StubService(), operator_tier="analyze"))) == set(
        manifest["tiers"]["analyze"]
    )
    assert asyncio.run(names(create_server(StubService(), operator_tier="stage"))) == set(
        manifest["tiers"]["stage"]
    )
    with pytest.raises(RuntimeError, match="server name"):
        create_server(StubService(), server_name="trade_republic")
    tool_descriptions = asyncio.run(names_with_descriptions(create_server(StubService())))
    description = tool_descriptions["tr_analyze"]
    assert all(name in description for name in SUPPORTED_INDICATORS)
    assert "MFI is returned on a 0–100 scale" in description
    assert "sma_50" not in description


async def names_with_descriptions(server):
    return {tool.name: tool.description for tool in await server.list_tools()}


def test_candle_tool_schema_advertises_supported_ranges():
    server = create_server(StubService())

    async def scenario():
        tools = await server.list_tools()
        return next(tool for tool in tools if tool.name == "tr_candles")

    tool = asyncio.run(scenario())

    assert tool.inputSchema["properties"]["range_"]["enum"] == [
        "1d", "5d", "1m", "3m", "1y", "5y", "max",
    ]
