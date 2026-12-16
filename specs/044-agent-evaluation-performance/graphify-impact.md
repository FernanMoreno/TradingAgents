# Graphify Impact Review

**Date:** 2026-12-10<br>
**Scope:** Research bundle → MCP → live/simulated services; chronological evaluator → Codex/Claude runners → JSONL process lifecycle → CLI progress.

## Graph evidence

The pre-existing `graphify-out/graph.json` contained 7,707 nodes but described the previous implementation: its live bundle call paths still pointed to separate quote/candles/analyze calls. That directory was already untracked user data, so it was preserved. A fresh code-only AST graph was generated outside the repository at `/tmp/tai-performance-graph-20261210/graphify-out/graph.json` (385 code files; 7,046 nodes; 22,743 edges) to inspect the current call paths without replacing the existing artifact.

Queries against that temporary graph found:

- `run_agent_evaluation` is called by `cli/simulation_commands.py` and tests; it selects Codex or Claude, constructs each timestamped review, and forwards progress through a safe callback.
- `CodexCodeRunner.run` now calls the shared `stream_jsonl_process`; Claude uses the same process helper.
- `TradeRepublicService.research_bundle` calls one identity lookup, `_quote_for_identity`, `_candles_for_identity`, and `_analyze_rows`, then identity-aware news and company-context helpers.
- `SimulatedTradeRepublicService.research_bundle` resolves one local identity for the quote and reuses one selected candle series for indicator calculation and optional history.

The graph edges were checked against the current source and the deterministic tests. The refreshed graph remains in `/tmp`; the repository's existing untracked `graphify-out/` was neither rewritten nor staged.

## Verified boundary

`tradingagents/traderepublic_mcp_tools.py` defines the common MCP tool contract. It delegates to either the live execution service or the scenario-only service. Import Linter confirms the simulation MCP does not import live broker/execution paths, and evaluator tests preserve chronological portfolio and fill behavior.
