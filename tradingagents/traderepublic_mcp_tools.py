"""Shared Trade Republic MCP tool registration for injected service adapters."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, StrictInt

from tradingagents.evaluation.decision_context import DecisionRecordInput

CandleRange = Literal["1d", "5d", "1m", "3m", "1y", "5y", "max"]
SearchAssetType = Literal["stock", "fund", "derivative", "crypto", "bond"]


def _normalize_order_quantity(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("quantity must be a positive whole number")
    if isinstance(value, int):
        quantity = value
    elif isinstance(value, float) and value.is_integer():
        quantity = int(value)
    else:
        raise ValueError("quantity must be a positive whole number")
    if quantity < 1:
        raise ValueError("quantity must be a positive whole number")
    return quantity


OrderQuantity = Annotated[
    StrictInt,
    BeforeValidator(_normalize_order_quantity),
    Field(
        description="A positive whole number of instrument units; fractional quantities are unsupported.",
        json_schema_extra={"minimum": 1},
    ),
]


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
    order_write = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=not simulated or blind,
        openWorldHint=not simulated or blind,
    )

    descriptions = {
        "tr_account_snapshot": "Read cash, positions, open orders, source, and observation time.",
        "tr_watchlists": "Read Trade Republic favorites and their stable ISIN/exchange identities.",
        "tr_search": (
            "Search instruments; results contain normalized ISIN and exchange fields. "
            "Supported asset_type filters are stock, fund, derivative, crypto, and bond; "
            "use fund when searching for ETFs."
        ),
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
        "tr_research_bundle": (
            "Build a bounded candidate brief with current cash, positions and favorites plus exact-listing "
            "quote, candle history, supported indicators, dated multi-source research and explicit gaps. "
            "Current-only or undated company context is labeled and excluded from historical evidence."
        ),
        "tr_orders": "Read normalized orders and fill state.",
        "tr_decision_context": (
            "Read the current account snapshot, configured non-secret risk mandate, requested candidate "
            "identity briefs, and bounded prior structured decisions available as of now. Current account "
            "and mandate facts are authoritative; identity-only candidates need separate research calls."
        ),
        "tr_record_decision": (
            "Append one bounded structured decision assertion to the account journal. "
            "Use only fields in the declared input schema. thesis_summary must be non-empty and is limited "
            "to 4,000 characters; keep it concise. Include only evidence_refs with a non-empty fingerprint "
            "returned by an MCP result; otherwise use an empty list. Keep each invalidation condition to "
            "300 characters. The server supplies timestamps and provenance; this cannot change order "
            "authority or risk limits."
        ),
        "tr_preview_order": (
            "Preview a supported order and current risk checks; it never sends an order. "
            "Quantity must be a positive whole number of instrument units; fractional quantities are unsupported."
        ),
        "tr_request_order": (
            "Request an exact order. By default it enters the owner-approval queue. If the account policy "
            "sets allow_live_auto=true, it may dispatch only when every live authorization and final risk "
            "gate passes."
            if not simulated or blind
            else (
                "Create an order in the local in-memory account; fills and balances are synthetic. "
                "This never dispatches to a live broker."
            )
        ),
        "tr_request_cancel_order": (
            "Request cancellation of one exact open order. Live cancellation waits for owner approval; "
            "the service rechecks broker status and will not replace the order until cancellation is confirmed."
        ),
    }
    descriptions["tr_request_order"] += (
        " Quantity must be a positive whole number of instrument units; fractional quantities are unsupported."
    )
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
        query: str, asset_type: SearchAssetType = "stock", page: int = 1, page_size: int = 20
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
        name="tr_research_bundle",
        description=descriptions["tr_research_bundle"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_research_bundle(
        isin: str,
        exchange_id: str | None = None,
        range_: CandleRange = "1y",
        indicators: list[str] | None = None,
        news_query: str | None = None,
        news_start_date: str | None = None,
        news_end_date: str | None = None,
        news_limit: int = 10,
        company_lookback_days: int = 365,
    ) -> dict[str, Any]:
        """Join current account/favorites context with one exact candidate's research."""
        return await safe_call(
            service.research_bundle,
            isin,
            exchange_id,
            range_=range_,
            indicators=indicators,
            news_query=news_query,
            news_start_date=news_start_date,
            news_end_date=news_end_date,
            news_limit=news_limit,
            company_lookback_days=company_lookback_days,
        )

    @server.tool(
        name="tr_decision_context",
        description=descriptions["tr_decision_context"],
        annotations=read_only,
        structured_output=True,
    )
    async def tr_decision_context(candidate_isins: list[str] | None = None) -> dict[str, Any]:
        """Read current account truth and bounded relevant structured decision memory."""
        return await safe_call(service.decision_context, candidate_isins=candidate_isins)

    @server.tool(
        name="tr_record_decision",
        description=descriptions["tr_record_decision"],
        annotations=local_write,
        structured_output=True,
    )
    async def tr_record_decision(record: DecisionRecordInput) -> dict[str, Any]:
        """Append one structured record; timestamps and source identity remain server-owned."""
        return await safe_call(service.record_decision, record.model_dump(mode="json"))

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
        quantity: OrderQuantity,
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
        annotations=order_write,
        structured_output=True,
    )
    async def tr_request_order(
        isin: str,
        side: Literal["buy", "sell"],
        quantity: OrderQuantity,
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

    @server.tool(
        name="tr_request_cancel_order",
        description=descriptions["tr_request_cancel_order"],
        annotations=local_write,
        structured_output=True,
    )
    async def tr_request_cancel_order(order_id: str) -> dict[str, Any]:
        """Request cancellation of one exact order; live execution requires owner approval."""
        return await safe_call(service.request_cancel_order, order_id)

    return server
