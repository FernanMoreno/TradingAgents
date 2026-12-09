# Tasks: Codex Historical Simulation Runner

## Phase 1: Setup

- [x] T001 Confirm Codex runner event/config contracts against the installed CLI in `specs/043-codex-simulation-runner/research.md`.
- [x] T002 Record Graphify impact and source-verified callers in `specs/043-codex-simulation-runner/graphify-impact.md`.

## Phase 2: Foundational contracts

- [x] T003 Add failing Codex JSONL parsing and tool-isolation tests in `tests/test_codex_code_runner.py` and `tests/test_traderepublic_agent_evaluator.py`.
- [x] T004 Add failing no-dollar-ceiling/token-accounting tests in `tests/test_traderepublic_agent_evaluator.py`.

## Phase 3: User Story 1 - Run the historical agent with GPT-6 Luna (Priority: P1)

**Goal**: Select GPT-6 Luna at high effort in the existing chronological simulator and preserve its order/tool trace.

**Independent Test**: Fake `codex exec --json` emits a final message, allowed MCP call, and token usage; the runner returns the expected response and trace, and the evaluator replays orders.

### Tests for User Story 1

- [x] T005 [P] [US1] Test Codex JSONL final-response, MCP-call metadata, and token parsing in `tests/test_codex_code_runner.py`.
- [x] T006 [P] [US1] Test Codex CLI command selection for model, effort, ephemeral mode, local MCP allowlist, Code Mode orchestration, and disabled direct shell in `tests/test_codex_code_runner.py`.

### Implementation for User Story 1

- [x] T007 [US1] Implement isolated Codex CLI runner and JSONL parser in `tradingagents/evaluation/codex_code_runner.py`.
- [x] T008 [US1] Dispatch `gpt-6-luna` evaluations to the Codex runner in `tradingagents/evaluation/traderepublic_agent_evaluator.py`.
- [x] T009 [US1] Add the model alias and provider-specific option handling to `cli/simulation_commands.py`.

## Phase 4: User Story 2 - Run without a dollar ceiling while retaining usage evidence (Priority: P1)

**Goal**: Allow the explicit no-cost-limit run to finish with unknown USD cost while reporting Codex token usage.

**Independent Test**: Multiple successful Codex turns without USD costs complete all scheduled reviews, aggregate tokens, and save a report with `model_cost_usd: null` and `model_cost_complete: false`.

### Tests for User Story 2

- [x] T010 [P] [US2] Test that unknown Codex USD cost does not stop turns when the evaluator budget is disabled in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T011 [P] [US2] Test CLI `--no-cost-limit` validation/output and unchanged Claude budget handling in `tests/test_traderepublic_agent_evaluator.py`.

### Implementation for User Story 2

- [x] T012 [US2] Make single-run USD budget optional and aggregate token usage without coercing unknown cost to zero in `tradingagents/evaluation/traderepublic_agent_evaluator.py`.
- [x] T013 [US2] Add explicit `--no-cost-limit` behavior and report output in `cli/simulation_commands.py`.
- [x] T014 [US2] Keep scenario-matrix aggregate budget finite and reject no-cost-limit mode for matrix runs in `tradingagents/evaluation/scenario_matrix.py` and its tests.

## Phase 5: User Story 3 - Keep the agent inside the simulated Trade Republic boundary (Priority: P1)

**Goal**: Prevent Codex built-ins, memory, credentials, or live broker/network access from entering the blind simulator.

**Independent Test**: Runner configuration and a fake transcript expose only the local simulation MCP; unexpected shell/browser/app events are rejected, and simulator request orders are replayed locally.

### Tests for User Story 3

- [x] T015 [P] [US3] Test rejection of unexpected non-MCP Codex events and non-allowlisted MCP calls in `tests/test_codex_code_runner.py`.
- [x] T016 [P] [US3] Test that the MCP launcher is the local blind simulator with no live credentials in `tests/test_codex_code_runner.py`.

### Implementation for User Story 3

- [x] T017 [US3] Disable Codex direct shell, browser/search, apps/plugins, memory, and session persistence; allow Code Mode only to orchestrate the scenario-backed MCP in `tradingagents/evaluation/codex_code_runner.py`.
- [x] T018 [US3] Document model selection, no-dollar-ceiling semantics, provider quotas, and isolation in `docs/simulation.md`.

## Phase 6: Polish and verification

- [x] T019 [P] Complete implementation-plan artifacts in `specs/043-codex-simulation-runner/quickstart.md` and `specs/043-codex-simulation-runner/contracts/codex-runner.md`.
- [x] T020 Run changed simulation tests, full project tests, Ruff, Import Linter, and `project-composition-check tai`; record unrelated date-sensitive suite failures in `research.md`.
- [x] T021 Perform `system-composition-review`, record results/risks in `specs/043-codex-simulation-runner/composition-review.md`, review final diff, and refresh Graphify if code changed.
- [x] T022 Run the 13-review GPT-6 Luna historical simulation and record its report path and outcome in `docs/simulation.md`.

## Phase 7: Handle Codex non-action JSONL items

- [x] T023 Add parser regressions for discarded reasoning/to-do metadata and sanitized errors for unsupported item types; preserve rejection of actual non-MCP actions in `tests/test_codex_code_runner.py`.
- [x] T024 Re-run the current-cash 41-review evaluation and audit its MCP calls, orders, fills, and completion state after the journal/order contract repair in Spec 041. It completed but exposed three remaining decision-journal validation errors.

## Phase 8: Complete the current-cash replay after journal payload repair

- [x] T025 Run the 41-review evaluation after Spec 041's continuation normalization and evidence-reference prompt guidance, then audit every MCP call and the order/fill ledger. Completed 41/41 reviews with 1,142 successful allowlisted MCP calls; decision records and order/fill/portfolio ledgers reconcile.

## Dependencies & Execution Order

- Setup and foundational contract checks precede provider implementation.
- US1 provides the Codex runner and model dispatch. US2 makes unknown cost compatible with a finite replay. US3 hardens the tool and memory boundary; all three are required before the live model run.
- Verification and the real historical run depend on all implementation stories.

## Parallel Opportunities

- T005/T006 and T010/T011/T015/T016 can be authored as independent tests, but all source changes are kept serial because they share evaluator and CLI contracts.
- Documentation tasks can be prepared while source tests are red.

## Implementation Strategy

1. Establish failing runner/config and evaluator accounting tests.
2. Implement the Codex runner and model dispatch.
3. Implement optional USD ceiling and token totals without changing Claude or matrix budget behavior.
4. Prove disabled tool/memory configuration, then run unit/full checks and one 13-review historical evaluation.
