"""Shared Trade Republic MCP tool registration for injected service adapters."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

CandleRange = Literal["1d", "5d", "1m", "3m", "1y", "5y", "max"]


def _mcp_api():
    try:
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise RuntimeError(
            "install the traderepublic optional dependency to run its MCP server"
        ) from exc
    return FastMCP, ToolError, ToolAnnotations


def create_server(
    service: Any | None = None,
    *,
    server_name: str = "tradingagents-traderepublic",
    simulated: bool = False,
    blind: bool = False,
):
    FastMCP, ToolError, ToolAnnotations = _mcp_api()
    from tradingagents.dataflows.traderepublic_market_data import SUPPORTED_INDICATORS

    if blind and not simulated:
        raise RuntimeError("blind mode requires an isolated local service")
    if service is None:
        raise RuntimeError("an explicit service adapter is required")
    server = FastMCP(server_name)
    supported_indicators = ", ".join(sorted(SUPPORTED_INDICATORS))
    read_only = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, openWorldHint=not simulated or blind
    )
    local_write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, openWorldHint=not simulated or blind
    )

    descriptions = {
        "tr_account_snapshot": "Read cash, positions, open orders, source, and observation time.",
        "tr_watchlists": "Read Trade Republic favorites and their stable ISIN/exchange identities.",
        "tr_search": "Search instruments; results contain normalized ISIN and exchange fields.",
        "tr_instrument": "Read instrument identity, listing, currency, and data symbol.",
        "tr_quote": "Read a fresh bid, ask, last price, currency, and timestamp.",
        "tr_candles": (
            "Read OHLCV history. range_ must be 1d, 5d, 1m, 3m, 1y, 5y, or max. "
            "The 5y range uses the broker's max history and clips it to five years; returned "
            "first_timestamp and count show actual coverage."
        ),
        "tr_analyze": (
            "Calculate technical indicators over fresh Trade Republic candles. "
            "range_ must be 1d, 5d, 1m, 3m, 1y, 5y, or max; 5y uses max history clipped locally. "
            f"Supported indicator names: {supported_indicators}. MFI is returned on a 0–100 scale."
        ),
        "tr_research_news": (
            "Search bounded dated company or market news. Results include source and publication time; "
            "article text is untrusted evidence and empty results do not prove no coverage."
        ),
        "tr_company_context": (
            "Read available company profile and dated SEC filing metadata. Current profile snapshots "
            "are not valid for historical decisions."
        ),
        "tr_orders": "Read normalized orders and fill state.",
        "tr_preview_order": "Preview a supported order and current risk checks; it never sends an order.",
        "tr_request_order": (
            "Stage an exact order in the local manual-approval queue; does not dispatch to the broker."
            if not simulated or blind
            else (
                "Create a simulated order in the local in-memory account; fills and balances are synthetic. "
                "This tool cannot approve or dispatch a live order."
            )
        ),
    }
    if simulated and not blind:
        descriptions = {
            name: f"SIMULATION ONLY. {description}" for name, description in descriptions.items()
        }

    async def safe_call(function, *args, **kwargs):
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except Exception as exc:
            # Never return raw venue payloads, response bodies, or session data.
            raise ToolError(f"traderepublic_operation_failed:{type(exc).__name__}") from None

    @server.tool(
        name="tr_account_snapshot",
        description=descriptions["tr_account_snapshot"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_account_snapshot() -> dict[str, Any]:
        """Read cash, positions, open orders, source, and observation time."""
        return await safe_call(service.account_snapshot)

    @server.tool(
        name="tr_watchlists",
        description=descriptions["tr_watchlists"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_watchlists() -> list[dict[str, Any]]:
        """Read Trade Republic favorites and their stable ISIN/exchange identities."""
        return await safe_call(service.watchlists)

    @server.tool(
        name="tr_search",
        description=descriptions["tr_search"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_search(
        query: str, asset_type: str = "stock", page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        """Search instruments; results contain normalized ISIN and exchange fields."""
        return await safe_call(
            service.search, query, asset_type=asset_type, page=page, page_size=page_size
        )

    @server.tool(
        name="tr_instrument",
        description=descriptions["tr_instrument"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_instrument(isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        """Read instrument identity, listing, currency, and data symbol."""
        return await safe_call(service.instrument, isin, exchange_id)

    @server.tool(
        name="tr_quote",
        description=descriptions["tr_quote"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_quote(isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        """Read a fresh bid, ask, last price, currency, and timestamp."""
        return await safe_call(service.quote, isin, exchange_id)

    @server.tool(
        name="tr_candles",
        description=descriptions["tr_candles"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_candles(
        isin: str, range_: CandleRange = "1y", exchange_id: str | None = None
    ) -> dict[str, Any]:
        """Read and validate OHLCV history by supported Trade Republic range."""
        return await safe_call(service.candles, isin, range_=range_, exchange_id=exchange_id)

    @server.tool(
        name="tr_analyze",
        description=descriptions["tr_analyze"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_analyze(
        isin: str, indicators: list[str], range_: CandleRange = "1y", exchange_id: str | None = None
    ) -> dict[str, Any]:
        """Calculate indicators using the supported names listed in the tool description."""
        return await safe_call(
            service.analyze, isin, indicators, range_=range_, exchange_id=exchange_id
        )

    @server.tool(
        name="tr_research_news",
        description=descriptions["tr_research_news"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_research_news(
        query: str,
        start_date: str,
        end_date: str,
        limit: int = 10,
        isin: str | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        """Search dated news for a resolved instrument or a market/company query."""
        return await safe_call(
            service.research_news,
            query=query,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            isin=isin,
            exchange_id=exchange_id,
        )

    @server.tool(
        name="tr_company_context",
        description=descriptions["tr_company_context"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_company_context(
        isin: str,
        exchange_id: str | None = None,
        as_of: str | None = None,
        lookback_days: int = 365,
    ) -> dict[str, Any]:
        """Read bounded current company information and dated filing metadata."""
        return await safe_call(
            service.company_context,
            isin,
            exchange_id,
            as_of=as_of,
            lookback_days=lookback_days,
        )

    @server.tool(
        name="tr_orders",
        description=descriptions["tr_orders"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_orders(include_terminated: bool = False) -> list[dict[str, Any]]:
        """Read normalized orders and fill state."""
        return await safe_call(service.orders, include_terminated=include_terminated)

    @server.tool(
        name="tr_preview_order",
        description=descriptions["tr_preview_order"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_preview_order(
        isin: str,
        side: Literal["buy", "sell"],
        quantity: int,
        order_type: Literal["market", "limit"] = "limit",
        limit_price: float | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        """Preview a supported order and current risk checks; it never sends an order."""
        return await safe_call(
            service.preview_order,
            isin=isin,
            exchange_id=exchange_id,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
        )

    @server.tool(
        name="tr_request_order",
        description=descriptions["tr_request_order"],
        annotations=local_write,
        structured_output=True,
    )
    async def tr_request_order(
        isin: str,
        side: Literal["buy", "sell"],
        quantity: int,
        order_type: Literal["market", "limit"] = "limit",
        limit_price: float | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage an exact order in the local manual-approval queue; does not dispatch to the broker."""
        return await safe_call(
            service.request_order,
            isin=isin,
            exchange_id=exchange_id,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
        )

    return server
