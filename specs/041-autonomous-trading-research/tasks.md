# Tasks: Research-Driven Trade Republic Trading Agent

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md), [contracts/trading-research.md](contracts/trading-research.md), [quickstart.md](quickstart.md)

## Phase 1: Foundational research contract

- [ ] T001 Define structured research records, source timestamps, vintage, and coverage status in `tradingagents/research/models.py` with fixture tests in `tests/test_trading_research_models.py`.
- [ ] T002 Add normalization and point-in-time filtering for news, prices, and company facts in `tradingagents/research/normalization.py` with boundary tests in `tests/test_trading_research_normalization.py`.
- [ ] T003 Define a research provider protocol and sanitized provider errors in `tradingagents/research/port.py` and `tradingagents/dataflows/errors.py`.

## Phase 2: User Story 1 - Research candidates from multiple sources (Priority: P1)

**Goal**: The agent can research an instrument using historical data, technical calculations, dated news, and available company/filing context.

**Independent Test**: Live and blind research tools return stable identity, source metadata, timestamps, bounded results, and explicit coverage gaps.

- [ ] T004 [US1] Add provider-contract tests for instrument news, query-based news, current company facts, filings, and partial provider coverage in `tests/test_traderepublic_research_data.py`.
- [ ] T005 [US1] Adapt existing Yahoo Finance and Alpha Vantage news/fundamental results to structured `ResearchItem` records in `tradingagents/dataflows/traderepublic_research.py`.
- [ ] T006 [US1] Resolve Trade Republic ISIN/exchange identities to supported research symbols and preserve mapping, adjustment, and vintage provenance in `tradingagents/research/traderepublic.py`.
- [x] T007 [US1] Add bounded instrument-news and text-query news search with publication-window filtering in `tradingagents/dataflows/yfinance_news.py` and `tradingagents/research/traderepublic.py`.
- [ ] T008 [US1] Add company facts and SEC filing retrieval with current-only versus point-in-time labels; exclude Alpha Vantage reports that lack a reliable report-publication date from historical steps in `tradingagents/research/traderepublic.py`.
- [x] T009 [US1] Register bounded instrument-news, query-news, and company-context tools with shared stable schemas and descriptions in `tradingagents/traderepublic_mcp_tools.py` and test live/blind parity in `tests/test_traderepublic_mcp.py`.
- [x] T010 [US1] Implement live research methods without including session data, raw payloads, or unbounded article text in `tradingagents/execution/broker/traderepublic/service.py`.

## Phase 3: User Story 2 - Make an evidence-backed decision (Priority: P1)

**Goal**: The agent compares opportunities and contrary evidence, states its risk thesis, and may hold cash.

**Independent Test**: A scripted agent run calls history, news, company context, and risk tools, then returns an auditable buy/sell/hold decision with dated evidence and invalidation conditions.

- [ ] T011 [US2] Add decision-output tests for dated evidence, contrary evidence, stale data, and valid no-trade decisions in `tests/test_traderepublic_operator.py`.
- [x] T012 [US2] Update the Trade Republic operator instructions to scan holdings, favorites, and bounded search results; research dated company/market news and filings; seek disconfirming evidence; and keep `hold` as a valid outcome in `.claude/agents/traderepublic_operator.md`.
- [x] T013 [US2] Update the shared workspace trading market-analysis skill with source coverage, point-in-time, catalyst, invalidation, and no-trade requirements in `/mnt/c/users/ferna/desktop/tai/.agents/skills/trading-market-analysis/SKILL.md` (outside this Git checkout; treat that change as workspace configuration).
- [ ] T014 [US2] Add a candidate research-bundle operation that combines account/favorites context with per-instrument evidence in `tradingagents/execution/broker/traderepublic/service.py`.
- [ ] T015 [US2] Add prompt-injection and bounded-content tests proving article text cannot alter tool permissions or risk limits in `tests/test_traderepublic_operator.py`.

## Phase 4: User Story 3 - Evaluate decisions in blind simulation (Priority: P1)

**Goal**: The agent uses the same research/order contract against local historical snapshots while an external evaluator controls time and measures results.

**Independent Test**: The evaluator advances chronologically, no future evidence appears, simulated orders use costs and gates, and results include net performance and a cash benchmark.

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

**Goal**: Research autonomy does not grant live dispatch or bypass account risk gates.

**Independent Test**: Research-only service tests cannot access the session; existing approval, freshness, risk, and unknown-outcome protections remain active.

- [ ] T023 [US4] Test that research tools cannot expose, read, or mutate the live session and cannot dispatch orders in `tests/test_traderepublic_research_security.py`.
- [x] T024 [US4] Verify live order previews still enforce identity, freshness, limits, and approval policy after research tool wiring in `tests/test_traderepublic_mcp.py`, `tests/test_traderepublic_service.py`, and `tests/test_traderepublic_orders.py`.

## Phase 6: Polish and cross-cutting verification

- [x] T025 Document provider coverage, source timestamps, history basis, candidate-universe limits, evaluator clock, deferred fills, FreeHand decision, and live-order boundary in `docs/execution.md` and `docs/simulation.md`.
- [x] T026 Run focused Trade Republic/dataflow/evaluator tests, Ruff, Import Linter, and `project-composition-check` for `tai`.
- [x] T027 Review the full diff and update the Graphify impact report with source-verified callers, data boundaries, clock ownership, and residual risks in `specs/041-autonomous-trading-research/graphify-impact.md`.

## Dependencies

- T001-T003 precede T004-T010.
- T005-T008 precede T009-T010.
- T009-T010 precede T011-T015.
- T001-T003 and T005-T010 precede T016-T022.
- T017-T021 precede T022, T028, and T029.
- T019 must be complete before T020 or T028; the simulator cannot use same-candle order fills for agent evaluation.
- T023-T024 follow shared live tool wiring and precede the final evaluation.
- T025-T027 follow implementation and evaluation.

## Parallel Opportunities

- T004 can run alongside T011 while the shared research model is stable.
- T016 can run alongside T023 because scenario validation and live-session isolation use separate modules.
- T005-T008 are provider-specific after T001-T003 define the common record contract.

## Implementation Strategy

1. Establish the data and timestamp contract with tests.
2. Expose read-only research tools for the live service and verify source attribution.
3. Update the agent's decision workflow to require broad evidence and permit no-trade decisions.
4. Add local, point-in-time research fixtures and runner-owned evaluation time.
5. Run a blind simulation with transaction costs; keep live order authority on its existing gates.
