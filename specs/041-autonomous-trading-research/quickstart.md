# Quickstart: Research and Blind Evaluation

## Prerequisites

- The repository environment and existing Trade Republic MCP dependencies.
- A local scenario containing timestamped price and research fixtures; no live session is required for blind evaluation.
- Optional provider credentials only when the selected data source requires them.

## Validate research tools

1. Start the live MCP with a valid file-backed session and call instrument resolution, historical candles, indicator analysis, instrument news, market-news search, and company context for a favorite.
2. Verify every result includes source and appropriate timestamps and that missing providers produce explicit coverage gaps.
3. Start the blind MCP against the local scenario and confirm the same tool names and schemas are listed.

## Validate point-in-time behavior

1. Select an evaluation timestamp with one news item before and one after it.
2. Request the research bundle for that step.
3. Confirm only the prior item and candles through that time are returned; current-only fundamentals are marked unavailable for historical use.

## Run a blind evaluation

1. Run the evaluator against a dated, multi-instrument scenario with transaction costs and a benchmark.
2. Confirm the model receives no simulation marker, shell access, browser, or live MCP server.
3. Review decisions, tool calls, orders, fills, fees, cash-only baseline, benchmark, net return, and drawdown.
4. Repeat with a no-trade policy and a candidate that passes the simulator gate; both runs must produce auditable reports.

## Expected outcome

The evaluation reports measured historical simulation results and assumptions. It does not assert future profitability. A live deployment requires a separately configured account-level risk mandate and explicit live authorization.
