# Composition Review: Simulation Budget Exhaustion Recovery

**Date**: 2026-12-08
**Feature**: [spec.md](spec.md)

## Changed subsystems

- Claude Code stream runner: `tradingagents/evaluation/claude_code_runner.py`.
- Blind replay state, order log, metrics, and report: `tradingagents/evaluation/traderepublic_agent_evaluator.py`.
- Scenario-matrix reserve configuration and report summary: `tradingagents/evaluation/scenario_matrix.py`.
- Single-evaluation CLI input and output: `cli/simulation_commands.py`.
- Regression tests and simulation guidance.

## Neighboring systems reviewed

- Scenario-backed `SimulatedTradeRepublicService` order-log writes and deferred fills.
- Evaluator order validation, duplicate-ID rejection, next-candle fills, and end-of-data cancellation.
- Evaluation report reader and matrix aggregate-cost handling.
- Blind runner MCP configuration and environment sanitization.

## Contracts and invariants checked

- Only Claude's structured `error_max_budget_usd` result becomes a budget stop; unrelated non-zero exits remain failures.
- Raw stderr and authentication diagnostics are still excluded from reports.
- A known cost from an incomplete turn is included in model spend; absent cost remains incomplete and prevents assuming matrix budget remains.
- A simulated order accepted before the budget event is validated and applied once; later candles still determine fill or cancellation.
- Incomplete turns do not count as completed decisions. The report records planned reviews, completed reviews, replay completion, stop reason, and any budget overrun.
- Live broker access, live credentials, browser tools, and network research remain disabled for the agent.

## Verification

- Full suite: `uv run pytest -q` — 2,507 passed, 2 skipped, 116 subtests passed; 20 existing runtime warnings.
- Final changed-surface tests: simulation matrix and agent evaluator — 22 passed.
- Earlier focused simulation suite: 75 passed.
- Ruff: passed for all changed Python source and test files.
- Import Linter: 4 contracts kept, 0 broken.
- `project-composition-check tai`: PASS.
- `tradingagents sim evaluate-agent --help`: confirmed the reserve option is exposed.
- Actual Claude Code 2.1.337 probe with a `$0.001` per-turn limit returned exit 1 and `error_max_budget_usd`, with reported usage `$0.0070888`. This reproduced the CLI behavior that the old runner discarded.
- Actual blind Sonnet medium replay with a `$2.00` cap completed its historical replay: 10 of 13 reviews, stopped at the `$0.25` reserve with `$0.1388` remaining, saved the report, and reported `$1.8612` model cost with no overrun. It recorded one unfilled/canceled SAP buy and no fills. No live broker or network was used during replay.

## Residual risks

- The exact result subtype from the old discarded 13-step run cannot be recovered; the controlled CLI probe reproduced the confirmed budget-exhaustion path, and the same long setup now stops cleanly before the insufficient reserve.
- The `$0.25` minimum turn reserve is a heuristic based on observed Sonnet turns. Unexpectedly expensive turns can still reach Claude's error result; any reported overrun is recorded, but the provider's cost limit is not a strict pre-charge guarantee.
- The recovery replay deliberately stopped after 10 of 13 planned reviews and made no fills. It verifies error recovery and report persistence, not strategy performance.
- Full semantic Graphify refresh did not run because 103 changed documentation/image files required an LLM key; code-only incremental extraction and clustering succeeded.

## Final verdict

**PASS WITH RISKS** — the reproduced budget-exhaustion path no longer aborts the evaluator or discards completed replay state. The remaining risks are explicit and visible in the report.
