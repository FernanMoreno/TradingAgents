# Graphify Impact: Blind Trade Republic MCP Evaluation

## Graphify availability

Neither graphify nor project-graph is installed or on PATH. graphify-out/.graphify_python points at an unavailable interpreter. The checked-in snapshot is dated 2026-10-08 and predates this implementation. graphify-out is untracked workspace content and remains untouched.

## Impact hypothesis verified against source

- tradingagents/simulation/scenario.py loads the local account and OHLCV files. Its Instrument model now carries optional identity metadata for Trade Republic MCP use.
- tradingagents/simulated_traderepublic_service.py loads only that scenario, maps its instruments to the shared Trade Republic Pydantic response models, calculates indicators from supplied candles, and keeps account/order state in memory under a lock. It does not import the live service or broker.
- tradingagents/traderepublic_sim_mcp_server.py always constructs SimulatedTradeRepublicService and injects it into the shared registration module. It does not import the production wrapper. Its optional blind flag changes only the agent-facing descriptions/results.
- tradingagents/traderepublic_mcp_tools.py registers all ten tool definitions and has no live-service dependency. tradingagents/traderepublic_mcp_server.py is the production wrapper: its normal no-service branch lazily imports TradeRepublicService, then delegates to the shared registration module. The live default remains.
- tradingagents/execution/broker/traderepublic/service.py is the live adapter neighbor. It builds broker/provider/execution state; the local MCP must not reach it.
- tradingagents/execution/broker/traderepublic/models.py supplies shared schemas. The isolated service reuses them without importing live service behavior.
- tradingagents/dataflows/traderepublic_market_data.py transforms supplied candles and calculates indicators using pandas/stockstats; source inspection confirms no network client in that module.
- tradingagents/simulation/engine.py and the CLI replay path remain separate. The MCP does not advance through bars, persist its portfolio, or reuse the replay runner.
- tests/test_traderepublic_mcp.py is the existing live-tool contract neighbor. tests/test_traderepublic_sim_mcp.py compares the same ten names/input schemas and exercises both local modes.
- .importlinter has an isolated simulator-MCP contract in addition to the preexisting offline simulation-core contract.
- .claude/agents/traderepublic_operator.md allowlists only the ten tools in trade_republic. User-level Claude and global OpenCode configuration route that neutral alias to the local blind entry point.

## Review surface

Scenario model and loader -> isolated service -> shared tool registration -> Claude/OpenCode stdio client and agent allowlist. Also review the unchanged live service/default branch, shared TR models, pure candle/indicator helper, offline replay package, process-local order state, and client configuration.

## Refresh decision

Do not regenerate the stale, untracked Graphify output in this environment. Graphify was unavailable; source inspection and the import architecture gate provide the current dependency review. Revisit Graphify when its interpreter is restored.
