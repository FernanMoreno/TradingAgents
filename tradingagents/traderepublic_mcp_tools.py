"""Shared Trade Republic MCP tool registration for injected service adapters."""

from __future__ import annotations

from typing import Any, Literal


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

    if blind and not simulated:
        raise RuntimeError("blind mode requires an isolated local service")
    if service is None:
        raise RuntimeError("an explicit service adapter is required")
    server = FastMCP(server_name)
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
        "tr_candles": "Read and validate OHLCV history by supported Trade Republic range.",
        "tr_analyze": "Calculate supported technical indicators over fresh Trade Republic candles.",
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

    def safe_call(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as exc:
            # Never return raw venue payloads, response bodies, or session data.
            raise ToolError(f"traderepublic_operation_failed:{type(exc).__name__}") from None

    @server.tool(
        name="tr_account_snapshot",
        description=descriptions["tr_account_snapshot"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_account_snapshot() -> dict[str, Any]:
        """Read cash, positions, open orders, source, and observation time."""
        return safe_call(service.account_snapshot)

    @server.tool(
        name="tr_watchlists",
        description=descriptions["tr_watchlists"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_watchlists() -> list[dict[str, Any]]:
        """Read Trade Republic favorites and their stable ISIN/exchange identities."""
        return safe_call(service.watchlists)

    @server.tool(
        name="tr_search",
        description=descriptions["tr_search"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_search(
        query: str, asset_type: str = "stock", page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        """Search instruments; results contain normalized ISIN and exchange fields."""
        return safe_call(
            service.search, query, asset_type=asset_type, page=page, page_size=page_size
        )

    @server.tool(
        name="tr_instrument",
        description=descriptions["tr_instrument"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_instrument(isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        """Read instrument identity, listing, currency, and data symbol."""
        return safe_call(service.instrument, isin, exchange_id)

    @server.tool(
        name="tr_quote",
        description=descriptions["tr_quote"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_quote(isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        """Read a fresh bid, ask, last price, currency, and timestamp."""
        return safe_call(service.quote, isin, exchange_id)

    @server.tool(
        name="tr_candles",
        description=descriptions["tr_candles"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_candles(isin: str, range_: str = "1y", exchange_id: str | None = None) -> dict[str, Any]:
        """Read and validate OHLCV history by supported Trade Republic range."""
        return safe_call(service.candles, isin, range_=range_, exchange_id=exchange_id)

    @server.tool(
        name="tr_analyze",
        description=descriptions["tr_analyze"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_analyze(
        isin: str, indicators: list[str], range_: str = "1y", exchange_id: str | None = None
    ) -> dict[str, Any]:
        """Calculate supported technical indicators over fresh Trade Republic candles."""
        return safe_call(service.analyze, isin, indicators, range_=range_, exchange_id=exchange_id)

    @server.tool(
        name="tr_orders",
        description=descriptions["tr_orders"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_orders(include_terminated: bool = False) -> list[dict[str, Any]]:
        """Read normalized orders and fill state."""
        return safe_call(service.orders, include_terminated=include_terminated)

    @server.tool(
        name="tr_preview_order",
        description=descriptions["tr_preview_order"],
        annotations=read_only,
        structured_output=True,
    )
    def tr_preview_order(
        isin: str,
        side: Literal["buy", "sell"],
        quantity: int,
        order_type: Literal["market", "limit"] = "limit",
        limit_price: float | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        """Preview a supported order and current risk checks; it never sends an order."""
        return safe_call(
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
    def tr_request_order(
        isin: str,
        side: Literal["buy", "sell"],
        quantity: int,
        order_type: Literal["market", "limit"] = "limit",
        limit_price: float | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage an exact order in the local manual-approval queue; does not dispatch to the broker."""
        return safe_call(
            service.request_order,
            isin=isin,
            exchange_id=exchange_id,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
        )

    return server
