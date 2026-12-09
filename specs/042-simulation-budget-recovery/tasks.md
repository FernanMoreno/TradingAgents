# Tasks: Simulation Budget Exhaustion Recovery

## Phase 1: Red tests

- [x] T001 [US1] Add a Claude runner test for a non-zero `error_max_budget_usd` stream result in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T002 [US1] Add evaluator tests for reserve-based stopping and budget-error order/cost preservation in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T003 [US1] Add a CLI assertion that early budget stopping is visible in `tests/test_traderepublic_agent_evaluator.py`.

## Phase 2: Implementation

- [x] T004 [US1] Parse structured Claude result subtype and return safe budget-exhaustion metadata in `tradingagents/evaluation/claude_code_runner.py`.
- [x] T005 [US1] Add minimum-turn-budget preflight, incomplete-turn cost/status accounting, and order-log processing in `tradingagents/evaluation/traderepublic_agent_evaluator.py`.
- [x] T006 [US1] Add the minimum-turn-budget option, early-stop output, and matrix manifest propagation in `cli/simulation_commands.py` and `tradingagents/evaluation/scenario_matrix.py`.
- [x] T007 [US1] Document budget-stop semantics and CLI output in `docs/simulation.md`.

## Phase 3: Verification

- [x] T008 [US1] Run simulation and matrix tests, full applicable tests, and `project-composition-check tai`.
- [x] T009 [US1] Review the final diff and record subsystem contracts and residual risks in `specs/042-simulation-budget-recovery/composition-review.md`.
- [x] T010 [US1] Refresh the Graphify impact analysis from verified source and record it in `specs/042-simulation-budget-recovery/graphify-impact.md`.
