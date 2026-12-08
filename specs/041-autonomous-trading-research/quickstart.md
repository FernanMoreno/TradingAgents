# Quickstart: Research and Blind Evaluation

## Prerequisites

- The repository environment and existing Trade Republic MCP dependencies.
- A local scenario containing timestamped price and research fixtures; no live session is required for blind evaluation.
- Optional provider credentials only when the selected data source requires them.

## Validate research tools

1. Start the live MCP with a valid file-backed session and call instrument resolution, historical candles, indicator analysis, instrument news, market-news search, and company context for a favorite.
2. Verify every result includes source and appropriate timestamps and that missing providers produce explicit coverage gaps.
3. Start the blind MCP against the local scenario and confirm the same tool names and schemas are listed.
4. Request a candidate brief for one favorite and one text-search result; verify exact identity, bounded source coverage, price basis, timestamps, and missing-data notes.

## Validate decision context

1. Seed a journal with dated buy, sell, hold, and unresolved-order records, including one stale thesis.
2. Read decision context at a later timestamp and verify that current account state wins over the stale thesis, only prior records are returned, and the serialized context stays under its configured budget.
3. Record a structured decision and verify that it stores references and summaries, not full article bodies, credentials, or raw conversation history.
4. Run at least 100 chronological evaluation steps and verify that prompt size remains bounded and the decision trace still stores the full private audit responses and prompt hashes.

## Validate point-in-time behavior

1. Select an evaluation timestamp with one news item before and one after it.
2. Request the research bundle for that step.
3. Confirm only the prior item and candles through that time are returned; current-only fundamentals are marked unavailable for historical use.

## Run a blind evaluation

1. Run the evaluator against a dated, multi-instrument scenario with transaction costs, supported interval metadata, and a benchmark.
2. Confirm the model receives no simulation marker, shell access, browser, or live MCP server.
3. Review decisions, tool calls, orders, fills, fees, cash-only baseline, benchmark, net return, and drawdown.
4. Repeat with a no-trade policy and a candidate that passes the simulator gate; both runs must produce auditable reports.
5. Verify annualized volatility and Sharpe use the declared interval convention; mixed/unknown intervals and short samples must display an unavailable reason.

## Compare a scenario matrix

1. Create a matrix manifest referencing at least three independent scenario files, with at least one holdout run and an aggregate model-cost ceiling.
2. Run the matrix evaluator. Confirm each run has a distinct state/output folder and the agent cannot read other runs.
3. Review the comparison report for data fingerprints, interval, currency, benchmark, market conditions, model costs, price basis, unmodeled costs, and comparability status.

## Validate live order gates without dispatching a real order

1. Use broker fixtures to confirm manual mode stages new orders and cancellation requests for owner action.
2. Verify automatic mode remains disabled with missing/invalid authorization, failed go-live criteria, missing protection, stale quotes, identity mismatch, risk-limit failure, or an active kill switch.
3. Verify that explicit test configuration plus all passing gates reaches the simulated/test broker only; do not use a real account for authorization tests.
4. Simulate cancellation timeout, partial fill, and fill/cancel race; confirm status reconciliation occurs once and a replacement is blocked until cancellation is confirmed.

## Expected outcome

The evaluation reports measured historical simulation results and assumptions. It does not assert future profitability. A live deployment requires a separately configured account-level risk mandate and explicit live authorization.
