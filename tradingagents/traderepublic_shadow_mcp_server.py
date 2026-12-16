"""Trade Republic shadow MCP server with ticker-only live market data."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any


def create_shadow_server(
    *,
    account_key: str,
    initial_cash: float,
    currency: str,
    service: Any | None = None,
    operator_tier: str | None = None,
    operator_client: str | None = None,
):
    if (not isinstance(account_key, str) or not account_key.startswith("shadow:")
            or len(account_key) > 160):
        raise ValueError("shadow account must use the isolated shadow: namespace")
    if service is None:
        from tradingagents.execution.audit import AuditLog
        from tradingagents.execution.broker.traderepublic.market_data_only import (
            TradeRepublicMarketDataOnly,
        )
        from tradingagents.execution.broker.traderepublic.service import execution_home
        from tradingagents.execution.broker.traderepublic.shadow import ShadowTradeRepublicBroker
        from tradingagents.execution.broker.traderepublic.shadow_service import (
            ShadowTradeRepublicService,
        )
        from tradingagents.execution.config import ExecutionDisabled, load_execution_config
        from tradingagents.execution.store import ExecutionStore

        home = Path(os.environ.get("TRADINGAGENTS_EXEC_HOME") or execution_home()).expanduser()
        try:
            config = load_execution_config(home / "execution.yaml")
        except ExecutionDisabled as exc:
            raise RuntimeError(f"shadow execution config is unavailable: {exc}") from None
        if config.allow_live:
            raise RuntimeError("shadow server rejects execution config with live authorization enabled")
        store = ExecutionStore(home / "state.db")
        market_data = TradeRepublicMarketDataOnly()
        broker = ShadowTradeRepublicBroker(
            store=store,
            account_key=account_key,
            initial_cash=initial_cash,
            currency=currency,
            market_data=market_data,
        )
        service = ShadowTradeRepublicService(
            broker=broker,
            market_data=market_data,
            store=store,
            audit=AuditLog(store),
            config=config,
            operator_tier=operator_tier or os.environ.get("TRADINGAGENTS_MCP_TIER", "stage"),
            operator_client=operator_client or os.environ.get("TRADINGAGENTS_MCP_CLIENT", "unknown"),
        )

    from tradingagents.traderepublic_mcp_tools import create_server

    return create_server(
        service,
        server_name="tradingagents-traderepublic-shadow",
        simulated=True,
        shadow=True,
        operator_tier=operator_tier,
        operator_client=operator_client,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tradingagents-traderepublic-shadow-mcp")
    parser.add_argument("--account", required=True, help="Isolated shadow:<owner-label> namespace")
    parser.add_argument("--initial-cash", type=float, required=True)
    parser.add_argument("--currency", required=True)
    args = parser.parse_args(argv)
    try:
        create_shadow_server(
            account_key=args.account,
            initial_cash=args.initial_cash,
            currency=args.currency,
        ).run(transport="stdio")
    except (RuntimeError, ValueError) as exc:
        print(f"Shadow MCP unavailable: {type(exc).__name__}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
