"""Local-only Trade Republic-shaped MCP backed by a simulation scenario."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService
from tradingagents.traderepublic_mcp_tools import create_server


def create_simulation_server(scenario_path: str | Path, *, blind: bool = False):
    """Build the same ``tr_*`` tools over an isolated, in-memory account."""
    service = SimulatedTradeRepublicService(scenario_path, blind=blind)
    return create_server(
        service,
        server_name="Trade Republic" if blind else "tradingagents-traderepublic-simulation",
        simulated=True,
        blind=blind,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tradingagents-traderepublic-sim-mcp")
    parser.add_argument("--scenario", required=True, help="local JSON simulation scenario")
    parser.add_argument(
        "--blind",
        action="store_true",
        help="serve the local account through the normal Trade Republic interface",
    )
    args = parser.parse_args(argv)
    try:
        create_simulation_server(args.scenario, blind=args.blind).run(transport="stdio")
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"invalid Trade Republic simulation scenario: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
