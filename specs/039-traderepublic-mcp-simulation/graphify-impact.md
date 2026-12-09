# Graphify Impact: Blind Trade Republic MCP Evaluation

## Graphify availability at original implementation review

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

## Graphify refresh: research-provenance repair (2026-12-09)

Graphify is now callable in this checkout. `graphify def` located `SimulatedTradeRepublicService` and its `research_news`, `company_context`, and `research_bundle` methods; `graphify chain create_simulation_server create_server` confirmed the simulation entry point delegates tool registration to the shared MCP factory. `graphify importers tradingagents/traderepublic_mcp_tools.py` identified the live and simulation wrappers plus the contract tests. Graphify did not return a caller edge for `research_bundle`; source inspection confirmed its use by the shared factory and a direct service test.

Source verification found that `tests/test_blind_agent_sees_normal_trade_republic_contract_and_data` checks ordinary read/order fields but does not inspect research provenance. The transparent-mode test intentionally expects `scenario_fixtures`. Direct blind MCP calls confirmed the research methods returned `provider=scenario_fixtures`, fixture-specific coverage notes, and nested `ResearchCoverageGap` entries with the same placeholder. These are the affected agent-facing boundaries; order-marker redaction remains correctly conditional on non-blind mode.

## Blind research and deferred-fill repair: Graphify refresh (2026-12-09)

`graphify update .` refreshed the code graph: 7,707 nodes, 21,590 links, and 269 communities. Graphify re-extracted six code files; it retained 725 nodes from 86 files that left the scan corpus under its fail-closed policy. The focused graph query located the simulation MCP factory and shared tool-registration path; source inspection verified the request path into `SimulatedTradeRepublicService.request_order` and order listing. Semantic extraction for documentation/images was not run.

The deferred-fill disclosure originated in the `request_order` result reason conditional when `defer_fills=True`. `CodexCodeRunner.run` passes `--blind --defer-fills`; the service stages the order, then the evaluator consumes its private order log and advances fills between dates. The MCP result crossed to the model before that evaluator-owned transition, so the exact `deferred_until_next_candle` reason disclosed the replay scheduler. The fix returns the neutral accepted reason only for blind deferred orders. Transparent results retain the explicit scheduler reason; `tr_orders` continues to expose ordinary open state and fill quantity.

Research provenance uses the same service-to-tool boundary: blind news, company context, and research bundle now replace internal `scenario_fixtures` and local fixture wording with neutral/unknown provenance while retaining genuine provider names and explicit coverage gaps. Both changes leave evaluator-private journals, portfolio state, order logs, and replay logic unchanged. FastMCP contract tests cover empty/populated research and blind/transparent deferred order results.

The latest graph refresh also includes the shared MCP schema correction: `tr_search` now exposes its supported asset-type literal values and guidance to query ETFs as `fund`; bounded decision records and the Codex evaluator share the corresponding journal contract. Order quantities are validated as positive whole instrument units, with runtime tests proving invalid values do not reach the service. Source and MCP schema tests verify these connections. The graph output is generated, untracked workspace state and is not included in the repository commit.
