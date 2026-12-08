"""Local-only Trade Republic-shaped MCP backed by a simulation scenario."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService
from tradingagents.traderepublic_mcp_tools import create_server


def create_simulation_server(
    scenario_path: str | Path,
    *,
    blind: bool = False,
    as_of: str | None = None,
    portfolio_state: dict | None = None,
    defer_fills: bool = False,
    order_log_path: str | Path | None = None,
    decision_journal_path: str | Path | None = None,
):
    """Build the same ``tr_*`` tools over an isolated, in-memory account."""
    service = SimulatedTradeRepublicService(
        scenario_path,
        blind=blind,
        as_of=as_of,
        portfolio_state=portfolio_state,
        defer_fills=defer_fills,
        order_log_path=order_log_path,
        decision_journal_path=decision_journal_path,
    )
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
    parser.add_argument("--as-of", help="evaluator-controlled ISO timestamp cutoff")
    parser.add_argument("--portfolio-state", help="JSON file with the evaluator-owned portfolio")
    parser.add_argument("--order-log", help="private JSON output file for submitted simulated orders")
    parser.add_argument("--decision-journal", help="private append-only structured decision journal")
    parser.add_argument(
        "--defer-fills", action="store_true",
        help="stage orders for the next eligible candle instead of filling at the current quote",
    )
    args = parser.parse_args(argv)
    try:
        state = None
        if args.portfolio_state:
            state = json.loads(Path(args.portfolio_state).read_text(encoding="utf-8"))
        create_simulation_server(
            args.scenario,
            blind=args.blind,
            as_of=args.as_of,
            portfolio_state=state,
            defer_fills=args.defer_fills,
            order_log_path=args.order_log,
            decision_journal_path=args.decision_journal,
        ).run(transport="stdio")
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"invalid Trade Republic simulation scenario: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
