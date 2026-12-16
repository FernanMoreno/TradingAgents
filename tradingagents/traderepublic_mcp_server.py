"""Live Trade Republic MCP entry point and service factory."""

from __future__ import annotations

import argparse
import sys
from typing import Any


def create_server(
    service: Any | None = None,
    *,
    server_name: str = "tradingagents-traderepublic",
    simulated: bool = False,
    blind: bool = False,
    operator_tier: str | None = None,
    operator_client: str | None = None,
):
    if blind:
        raise RuntimeError("blind mode requires an isolated local service")
    if simulated:
        raise RuntimeError("a local simulated service is required for the simulation MCP")
    from tradingagents.traderepublic_mcp_tools import (
        _mcp_api,
        create_server as register_tools,
    )

    _mcp_api()
    if service is None:
        from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

        service = TradeRepublicService()

    return register_tools(
        service,
        server_name=server_name,
        simulated=simulated,
        blind=blind,
        operator_tier=operator_tier,
        operator_client=operator_client,
    )


def serve() -> None:
    create_server().run(transport="stdio")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tradingagents-traderepublic-mcp")
    parser.parse_args(argv)
    try:
        serve()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
