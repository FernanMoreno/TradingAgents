# Tasks: Research-Driven Trade Republic Trading Agent

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md), [contracts/trading-research.md](contracts/trading-research.md), [quickstart.md](quickstart.md)

## Phase 1: Foundational research contract

- [x] T001 Define structured research records, source timestamps, vintage, and coverage status in `tradingagents/research/models.py` with fixture tests in `tests/test_trading_research_models.py`.
- [x] T002 Add normalization and point-in-time filtering for news, prices, and company facts in `tradingagents/research/normalization.py` with boundary tests in `tests/test_trading_research_normalization.py`.
- [x] T003 Define a research provider protocol and sanitized provider errors in `tradingagents/research/port.py` and `tradingagents/dataflows/errors.py`.

## Phase 2: User Story 1 - Research candidates from multiple sources (Priority: P1)

**Goal**: The agent can research an instrument using historical data, technical calculations, dated news, and available company/filing context.

**Independent Test**: Live and blind research tools return stable identity, source metadata, timestamps, bounded results, and explicit coverage gaps.

- [x] T004 [US1] Add provider-contract tests for instrument news, query-based news, current company facts, filings, and partial provider coverage in `tests/test_traderepublic_research_data.py`.
- [x] T005 [US1] Adapt existing Yahoo Finance and Alpha Vantage news/fundamental results to structured `ResearchItem` records in `tradingagents/dataflows/traderepublic_research.py`.
- [x] T006 [US1] Resolve Trade Republic ISIN/exchange identities to supported research symbols and preserve mapping, adjustment, and vintage provenance in `tradingagents/research/traderepublic.py`.
- [x] T007 [US1] Add bounded instrument-news and text-query news search with publication-window filtering in `tradingagents/dataflows/yfinance_news.py` and `tradingagents/research/traderepublic.py`.
- [x] T008 [US1] Add company facts and SEC filing retrieval with current-only versus point-in-time labels; exclude Alpha Vantage reports that lack a reliable report-publication date from historical steps in `tradingagents/research/traderepublic.py`.
- [x] T009 [US1] Register bounded instrument-news, query-news, and company-context tools with shared stable schemas and descriptions in `tradingagents/traderepublic_mcp_tools.py` and test live/blind parity in `tests/test_traderepublic_mcp.py`.
- [x] T010 [US1] Implement live research methods without including session data, raw payloads, or unbounded article text in `tradingagents/execution/broker/traderepublic/service.py`.

## Phase 3: User Story 2 - Make an evidence-backed decision (Priority: P1)

**Goal**: The agent compares opportunities and contrary evidence using current account facts and bounded, structured prior decision context; it states its risk thesis and may hold cash.

**Independent Test**: A scripted agent run receives a current portfolio/risk snapshot, candidate research, and several dated prior records including one stale thesis; it returns an auditable buy/sell/hold decision within the configured context budget and does not receive full prior conversations as memory.

- [x] T011 [US2] Add decision-output tests for dated evidence, contrary evidence, stale data, and valid no-trade decisions in `tests/test_traderepublic_operator.py`.
- [x] T012 [US2] Update the Trade Republic operator instructions to scan holdings, favorites, and bounded search results; research dated company/market news and filings; seek disconfirming evidence; and keep `hold` as a valid outcome in `.claude/agents/traderepublic_operator.md`.
- [x] T013 [US2] Update the shared workspace trading market-analysis skill with source coverage, point-in-time, catalyst, invalidation, and no-trade requirements in `/mnt/c/users/ferna/desktop/tai/.agents/skills/trading-market-analysis/SKILL.md` (outside this Git checkout; treat that change as workspace configuration).
- [x] T014 [US2] Add a candidate research-bundle operation that combines account/favorites context with per-instrument evidence in `tradingagents/execution/broker/traderepublic/service.py`.
- [x] T015 [US2] Add prompt-injection and bounded-content tests proving article text cannot alter tool permissions or risk limits in `tests/test_traderepublic_operator.py`.

## Phase 4: User Story 3 - Evaluate decisions in blind simulation (Priority: P1)

**Goal**: The agent uses the same research/order contract against local historical snapshots while an external evaluator controls time and measures results with interval-aware metrics and repeatable scenario comparisons.

**Independent Test**: The evaluator advances chronologically, no future evidence appears, simulated orders use costs and gates, annualized metrics match the data interval or are withheld with a reason, and a matrix report compares separate runs including a holdout window.

- [x] T016 [US3] Extend the strict scenario schema with optional dated research fixtures and backward-compatible validation in `tradingagents/simulation/scenario.py` and `tests/test_simulation_scenario.py`.
- [x] T017 [US3] Add local-only blind research methods with the same response schemas as live methods in `tradingagents/simulated_traderepublic_service.py`.
- [x] T018 [US3] Add evaluator-owned `as_of` filtering for candles, news, filings, and facts in `tradingagents/simulated_traderepublic_service.py` with no-lookahead tests in `tests/test_traderepublic_sim_mcp.py`.
- [x] T019 [US3] Add evaluator state for cash, positions, average costs, pending orders, and fills; settle requests only on later eligible candles using the configured fill model in `tradingagents/evaluation/traderepublic_agent_evaluator.py`.
- [x] T020 [US3] Add a Claude Code runner that invokes the operator with only an isolated blind MCP config, no built-in tools, a model/effort selection, and a total cost ceiling in `tradingagents/evaluation/claude_code_runner.py`.
- [x] T021 [US3] Calculate net return, costs, turnover, exposure, drawdown, cash and buy-and-hold baselines, tool/model traces, and data fingerprints in `tradingagents/evaluation/traderepublic_agent_evaluator.py` with report tests in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T022 [US3] Verify live and blind research/order schemas match while blind mode exposes no simulation label, network fetch, live broker import, evaluator clock, or non-MCP tool in `tests/test_traderepublic_sim_mcp.py`.
- [x] T028 [US3] Add a CLI command for bounded chronological agent evaluation with configurable cadence, steps, and model-call budget in `cli/simulation_commands.py` and `tests/test_traderepublic_agent_evaluator.py`.
- [x] T029 [US3] Run a bounded blind Sonnet medium pilot after the replay passes, and record its scenario, decisions, costs, results, and limitations in `docs/simulation.md`.

## Phase 5: User Story 4 - Preserve live order boundaries (Priority: P1)

**Goal**: Research autonomy does not grant live dispatch or bypass account risk gates; automatic live orders are possible only through explicit account authorization, and order cancellation/replacement follows status-first recovery.

**Independent Test**: Research-only service tests cannot access the session; manual mode stages order actions; automatic mode remains disabled without every explicit live authorization; freshness, identity, risk, protection, kill-switch, and unknown-outcome checks remain active.

- [x] T023 [US4] Test that research tools cannot expose, read, or mutate the live session and cannot dispatch orders in `tests/test_traderepublic_research_security.py`.
- [x] T024 [US4] Verify live order previews still enforce identity, freshness, limits, and approval policy after research tool wiring in `tests/test_traderepublic_mcp.py`, `tests/test_traderepublic_service.py`, and `tests/test_traderepublic_orders.py`.

## Phase 6: Polish and cross-cutting verification

- [x] T025 Document provider coverage, source timestamps, history basis, candidate-universe limits, evaluator clock, deferred fills, FreeHand decision, and live-order boundary in `docs/execution.md` and `docs/simulation.md`.
- [x] T026 Run focused Trade Republic/dataflow/evaluator tests, Ruff, Import Linter, and `project-composition-check` for `tai`.
- [x] T027 Review the full diff and update the Graphify impact report with source-verified callers, data boundaries, clock ownership, and residual risks in `specs/041-autonomous-trading-research/graphify-impact.md`.

## Phase 7: User Story 2 - Structured decision context (Priority: P1)

**Goal**: Replace unbounded prior-response prompting with current account truth and traceable, bounded decision records shared by live and blind tools.

**Independent Test**: Run 100 decisions with a fixed context limit; only relevant, dated records no later than the current step appear, current broker state overrides stale memory, and full responses remain only in private audit output.

- [x] T030 [US2] Add failing tests for decision-record validation, selection budget, stale records, and current-state precedence in `tests/test_traderepublic_decision_context.py`.
- [x] T031 [US2] Implement `DecisionMemoryRecord`, `DecisionContextPolicy` (server-owned size/record caps), and deterministic bounded record selection in `tradingagents/evaluation/decision_context.py`, `tradingagents/execution/config.py`, and `tradingagents/simulation/scenario.py`.
- [x] T032 [US2] Add failing tests for live-account and blind-run journal isolation, as-of filtering, and append-only record outcomes in `tests/test_traderepublic_decision_journal.py`.
- [x] T033 [US2] Persist structured decision records by account/run scope in `tradingagents/execution/store.py` and `tradingagents/simulated_traderepublic_service.py` without storing credentials or article bodies.
- [x] T034 [US2] Expose shared `tr_decision_context` and `tr_record_decision` tools with identical live/blind schemas in `tradingagents/traderepublic_mcp_tools.py` and both server factories.
- [x] T035 [US2] Update `.claude/agents/traderepublic_operator.md` to produce bounded structured thesis/evidence/invalidation records and verify the format in `tests/test_traderepublic_decision_context.py`.

## Phase 8: User Story 3 - Credible scenario evaluation (Priority: P1)

**Goal**: Report only supported, frequency-correct metrics and compare independently configured periods and universes without leaking data between runs.

**Independent Test**: Evaluate daily and intraday fixtures, a mixed-interval fixture, missing metadata, and a matrix with three runs and a holdout; verify correct periods/year, explicit unavailable reasons, isolated run outputs, and an aggregate budget.

- [x] T036 [US3] Add failing tests for daily/intraday/weekly frequency conventions, mixed intervals, missing provenance, and insufficient samples in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T037 [US3] Replace fixed-252 annualization with validated interval-aware metrics and provenance in `tradingagents/evaluation/traderepublic_agent_evaluator.py` and `tradingagents/simulation/scenario.py`.
- [x] T038 [US3] Add failing tests for scenario-matrix manifest validation, holdout labeling, per-run isolation, comparability, and total model budget in `tests/test_simulation_matrix.py`.
- [x] T039 [US3] Implement the scenario-matrix schema, independent run orchestration, aggregate cost enforcement, and comparison report in `tradingagents/evaluation/scenario_matrix.py`.
- [x] T040 [US3] Add `sim evaluate-agent-matrix` with reproducible per-run output and report paths in `cli/simulation_commands.py` and verify it in `tests/test_simulation_matrix.py`.
- [x] T041 [US3] Add model-version availability, price-adjustment basis, and modeled/unmodeled cost fields to evaluation reports in `tradingagents/evaluation/traderepublic_agent_evaluator.py` with report tests in `tests/test_traderepublic_agent_evaluator.py`.

## Phase 9: User Story 4 - Explicit live policy and order lifecycle (Priority: P1)

**Goal**: Keep manual approval as default while allowing account-authorized automatic dispatch and safe status-first cancellation/replacement.

**Independent Test**: A deny-by-default test matrix proves missing live confirmation, failed go-live evaluation/protection, unset policy, stale quote, identity/risk failure, and kill-switch block dispatch; an authorized test broker receives one valid request; cancellation timeouts never produce blind retries or replacement orders.

- [x] T042 [US4] Add failing live-MCP tests for the explicit authorization matrix and failing cancellation/replacement tests for pending, terminal, partial-fill, and timeout states in `tests/test_traderepublic_mcp.py` and `tests/test_execution_live_guard.py`.
- [x] T043 [US4] Factor CLI live preflight into a reusable fail-closed authorization service and apply it to Trade Republic MCP requests in `tradingagents/execution/live_authorization.py`, `cli/exec_commands.py`, and `tradingagents/execution/broker/traderepublic/service.py`.
- [x] T044 [US4] Add explicit `allow_live_auto: false` policy and route MCP/CLI requests through `PolicyStore` and normal approval/risk gates in `tradingagents/execution/approval.py` and `tradingagents/execution/broker/traderepublic/service.py`.
- [x] T045 [US4] Add an auditable persisted cancellation-request model and manual owner-approval flow in `tradingagents/execution/models.py`, `tradingagents/execution/store.py`, and `cli/exec_commands.py`.
- [x] T046 [US4] Expose `tr_request_cancel_order` with live and blind implementations sharing one schema in `tradingagents/traderepublic_mcp_tools.py`, `tradingagents/execution/broker/traderepublic/service.py`, and `tradingagents/simulated_traderepublic_service.py`.
- [x] T047 [US4] Reuse and verify the service's status-first cancellation reconciliation from the new MCP request path, and block replacement until broker-confirmed cancellation in `tradingagents/execution/broker/traderepublic/service.py` with race/timeout tests in `tests/test_traderepublic_service.py`.
- [x] T048 [US4] Add isolation tests proving research/context tools cannot read sessions or alter order authority, while cancellation tools cannot bypass the configured mode, in `tests/test_traderepublic_research_security.py`.

## Phase 10: Polish and full verification

**Purpose**: Align documentation and verify all user stories compose under the existing repository gates.

- [x] T049 Update `docs/execution.md`, `docs/simulation.md`, and the Trade Republic operator instructions with structured context, matrix reports, frequency assumptions, live authorization, and cancellation behavior.
- [x] T051 [US4] Make shared MCP order-request descriptions and annotations accurately disclose policy-controlled live dispatch and local-only simulation effects, with runtime-independent metadata assertions in `tests/test_traderepublic_mcp.py` and `tests/test_traderepublic_sim_mcp.py`.
- [x] T050 Run focused and full applicable tests, Ruff, Import Linter, and `project-composition-check tai`; review the final diff and refresh `specs/041-autonomous-trading-research/graphify-impact.md` with source-verified residual risks.

## Phase 11: MCP schema guidance and structured journal bounds

**Independent Test**: Inspect the shared MCP schemas. Search exposes only supported asset filters and tells the agent to use `fund` for ETF searches. A 2,500-character decision summary records successfully, while a summary over the documented 4,000-character limit is rejected. Preview and request order schemas require positive integer quantities and describe whole instrument units.

- [x] T052 [P] Add regression tests for the search asset-type enum and a valid 1,500-character decision summary in `tests/test_traderepublic_mcp.py` and `tests/test_traderepublic_decision_context.py`.
- [x] T053 Align the shared MCP search schema/description, decision-summary validation bound, and model-agnostic Trade Republic operator instructions with the supported contract.
- [x] T054 Run focused and full tests, Import Linter, Graphify refresh, project composition check, and composition review; update `specs/041-autonomous-trading-research/graphify-impact.md` and `specs/041-autonomous-trading-research/composition-review.md`.

## Phase 12: Align order and journal contracts with agent output

**Independent Test**: The journal schema accepts a 2,500-character thesis and rejects a thesis over 4,000 characters; the agent prompt says to use only declared fields. Both order tools publish a positive integer quantity and reject boolean/fractional values at runtime without calling the service. A full blind replay completes with no failed MCP calls.

- [x] T055 Raise the shared decision-summary bound to 4,000 characters, publish the allowed fields and whole-unit quantity constraint, use strict integer validation, and add schema/runtime/prompt regressions in the decision context, MCP tool and evaluator tests.
- [x] T056 Repeat the current-cash 41-review evaluation from a fresh read-only account snapshot and audit every MCP call, order, fill and execution boundary. The completed run exposed three remaining decision-journal input errors, recorded below.

## Phase 13: Normalize malformed journal payloads and guide evidence references

**Independent Test**: A `thesis_summary2` continuation is joined into the bounded thesis while other unknown fields remain rejected. The MCP prompt requires a non-empty thesis and only non-empty evidence fingerprints returned by tools. A complete current-cash replay has no failed MCP calls.

- [x] T057 Join numbered thesis continuation fields into one bounded summary, strengthen journal/evidence guidance, and add model/MCP/prompt regressions.
- [x] T058 Repeat the 41-review current-cash evaluation from a fresh read-only account snapshot; audit tool statuses and reconcile orders, fills, and portfolio ledger. Final run completed 41/41 with 1,142 successful MCP calls, six fills, one canceled order, and report/ledger reconciliation.

## Dependencies

- T001-T003 precede T004-T010.
- T005-T008 precede T009-T010.
- T009-T010 precede T011-T015.
- T001-T003 and T005-T010 precede T016-T022.
- T017-T021 precede T022, T028, and T029.
- T019 must be complete before T020 or T028; the simulator cannot use same-candle order fills for agent evaluation.
- T023-T024 follow shared live tool wiring and precede the final evaluation.
- T025-T027 follow implementation and evaluation.
- T030-T031 precede T032-T035; journal storage and shared tools remain isolated by live account versus blind scenario.
- T036-T037 precede T038-T041; matrix evaluation may reuse only interval-validated report outputs.
- T042 precedes T043-T048; live auto policy and cancellation work cannot begin until deny-by-default failures are reproduced.
- T043-T045 precede T046; T046 precedes T047; replacement must wait for confirmed cancellation.
- T049-T050 follow all story work and the full composition review.
- T051 precedes T050; shared MCP metadata must be trustworthy before final verification.

## Parallel Opportunities

- T004 can run alongside T011 while the shared research model is stable.
- T016 can run alongside T023 because scenario validation and live-session isolation use separate modules.
- T005-T008 are provider-specific after T001-T003 define the common record contract.
- T030 and T036 can be drafted independently after their referenced contracts are stable; implementation remains sequential after red tests.
- T038 can be drafted while T036 is written because it uses a separate scenario-matrix test module; T039 waits for the interval/report contract from T037.

## Implementation Strategy

1. Finish normalized, dated research records and the combined candidate brief.
2. Replace transcript carry-forward with bounded structured decision context and account/run-isolated journals.
3. Correct interval and price-basis reporting, then add repeatable matrix evaluation with holdout and aggregate budget.
4. Share a fail-closed live preflight and account policy across CLI/MCP; retain manual approval unless explicitly authorized.
5. Add audited cancellation/replacement behavior that never retries an ambiguous broker action.
6. Run story-level tests and project composition checks; record remaining market-data and strategy-validation limitations.
