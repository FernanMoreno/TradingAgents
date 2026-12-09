# Graphify Impact: Codex Historical Simulation Runner

**Date**: 2026-12-09

## Incremental code-graph refresh (2026-12-09)

Graphify's code-only graph contains 7,707 nodes, 21,590 links, and 269 communities. The refresh after the runner's top-level web-search configuration change re-extracted four AST files (13 of 498 scanned files had changed) and retained 725 nodes from 86 files that left its scan corpus under the fail-closed policy. The latter is a known corpus-filter warning; generated graph output remains untracked. This refresh covers code, not the changed Markdown artifacts.

Graphify locates `CodexCodeRunner` in `tradingagents/evaluation/codex_code_runner.py` and identifies the evaluator and tests around `run_agent_evaluation`. It does not record a reliable edge for the dynamic CLI-to-evaluator call. Source inspection confirms the CLI invokes `run_agent_evaluation`, which selects the runner by model and calls the runner once per scheduled timestamp. The source also confirms the runner now sets top-level `web_search = "disabled"`, in addition to the feature flag, and parses only the local Trade Republic MCP allowlist. The evaluator prompt independently forbids web search in historical replay. Tests cover both settings and continue to reject unsupported action events.

## Graph findings

- The refreshed graph has 7,707 nodes and returned the relevant evaluation nodes: `cli/simulation_commands.py::evaluate_agent`, `run_agent_evaluation`, `ClaudeCodeRunner`, `_metrics`, `read_agent_evaluation`, `run_scenario_matrix`, `SimulatedTradeRepublicService`, and the evaluator/CLI test modules.
- The broad traversal also returned unrelated generic `run`, `evaluate`, and `_metrics` nodes; those are not treated as call evidence.
- The graph has no reliable direct call edge from `run_agent_evaluation` to the dynamically selected runner. Source inspection confirms the evaluator creates `ClaudeCodeRunner` when `runner` is absent and calls the injected runner at each decision timestamp (`tradingagents/evaluation/traderepublic_agent_evaluator.py`, lines 351-420 and 500-515).
- `cli/simulation_commands.py::evaluate_agent` passes model, effort, maximum steps, and USD budget into `run_agent_evaluation`; it formats cost numerically (`cli/simulation_commands.py`, lines 81-140).
- `_metrics` emits model cost/budget values and `run_agent_evaluation` stops when cost is unknown (`tradingagents/evaluation/traderepublic_agent_evaluator.py`, lines 224-306 and 475-585). This is the first boundary that must change for Codex subscription turns without USD cost.
- `run_scenario_matrix` validates Claude aliases and aggregates finite USD costs (`tradingagents/evaluation/scenario_matrix.py`, lines 120-140 and 342-430). This feature keeps the matrix boundary unchanged.
- The local simulator entry point creates `SimulatedTradeRepublicService` and exposes the Trade Republic-shaped MCP over stdio (`tradingagents/traderepublic_sim_mcp_server.py`, lines 14-68); it does not instantiate the live broker service.
- Direct tests are in `tests/test_traderepublic_agent_evaluator.py`; matrix budget invariants are in `tests/test_simulation_matrix.py`.

## Source-verified impact surface

- **Provider adapter**: `tradingagents/evaluation/codex_code_runner.py` consumes Codex JSONL item events and token usage, configures the top-level web-search mode as disabled, and rejects unexpected action events.
- **Dispatch and accounting**: `tradingagents/evaluation/traderepublic_agent_evaluator.py`, model routing, optional cost ceiling, token aggregation, and report values.
- **CLI**: `cli/simulation_commands.py`, model alias, explicit no-cost-limit flag, and null-safe output.
- **Local MCP boundary**: reuse `tradingagents/traderepublic_sim_mcp_server.py` with the same 16-tool allowlist from the Claude runner; no live broker imports.
- **Compatibility consumers**: scenario matrix remains Claude-only and requires numeric aggregate cost. It must not receive the no-cost-limit mode.
- **Report/docs/tests**: evaluator tests, CLI test, matrix regression, and `docs/simulation.md`.

## Invariants to preserve

- Codex sees only the scenario-backed `trade_republic` MCP through its required Code Mode orchestrator; direct shell/execution, top-level web search, browser, apps/plugins, live credentials, and session memory remain unavailable.
- Codex Code Mode is available only as an orchestrator for the allowlisted MCP tools. Shell remains disabled, and unknown event types fail closed.
- Codex `reasoning` and `todo_list` JSONL items are non-action metadata: discard their contents, while preserving fail-closed handling for command, web, file-change, collaboration, and non-allowlisted MCP events.
- The local MCP order log remains evaluator-owned; order IDs are validated once and fills/cancellations occur only during the later-candle replay.
- Unknown USD cost stays unknown. Token counts are tracked separately and never converted to an invented dollar amount.
- A no-cost-ceiling run still has a finite `max_steps`, evaluation date window, and per-turn timeout; external ChatGPT plan and service quotas still apply.
- Claude's numeric cost budget and scenario-matrix aggregate ceiling remain unchanged.
