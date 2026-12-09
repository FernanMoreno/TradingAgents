# Graphify Impact: Simulation Budget Exhaustion Recovery

**Date**: 2026-12-08

## Graph findings

- `graphify query` identified `cli/simulation_commands.py::evaluate_agent`, `ClaudeCodeRunner.run`, `run_agent_evaluation`, `_metrics`, `read_agent_evaluation`, and `run_scenario_matrix` as the related workflow nodes.
- `graphify tests ClaudeCodeRunner` identified `tests/test_traderepublic_agent_evaluator.py` as the direct runner/evaluator contract test surface.
- The graph has no reliable call edge from `run_agent_evaluation` to `ClaudeCodeRunner.run`; source inspection confirms the evaluator creates `ClaudeCodeRunner` when no runner is injected and invokes `runner.run` for each selected date (`tradingagents/evaluation/traderepublic_agent_evaluator.py`, lines 403-517).
- The incremental code-only refresh completed on 2026-12-08: 7 changed code files were extracted, producing 7,635 nodes and 21,415 edges. `graphify cluster-only .` rebuilt the community report. Full semantic refresh was unavailable because 103 changed docs/images would require an LLM extraction key; those document nodes were not refreshed.

## Source-verified impact surface

- **CLI input/output**: `cli/simulation_commands.py`, lines 81-140, owns `sim evaluate-agent` flags and the user-visible summary.
- **Runner boundary**: `tradingagents/evaluation/claude_code_runner.py`, lines 72-139 and 230-272, owns stream parsing, subprocess arguments, restricted MCP configuration, and stderr sanitization.
- **Replay state**: `tradingagents/evaluation/traderepublic_agent_evaluator.py`, lines 475-591 and 680-701, owns remaining-budget checks, simulator order-log ingestion, candle fills, decision trace, and report persistence.
- **Aggregate consumer**: `tradingagents/evaluation/scenario_matrix.py`, lines 122-141, 342-356, and 379-417, validates/passes the reserve, reads reports, and stops when model-cost completeness is unknown.
- **Side-effect source**: the scenario-backed MCP writes accepted simulated requests to the per-turn order log; the evaluator applies them to the local order/fill state.

## Invariants to preserve

- Only `error_max_budget_usd` is treated as budget exhaustion; timeout, authentication, MCP, and generic process errors remain distinct failures.
- Raw stderr, local authentication data, and live session credentials do not enter reports.
- Known partial-turn cost and valid local orders are retained exactly once.
- Incomplete turns do not count as successful agent decisions.
- No live Trade Republic server or network is added to the blind evaluation path.
