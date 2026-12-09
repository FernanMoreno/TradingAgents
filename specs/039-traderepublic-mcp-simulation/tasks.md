# Tasks: Blind Trade Republic MCP Evaluation

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md), [contracts/traderepublic-simulation-tools.md](contracts/traderepublic-simulation-tools.md)

## Phase 1: Schema and isolated service foundation

- [x] T001 Extend scenario instruments with optional strict Trade Republic identity metadata and validate complete unique identities for MCP use.
- [x] T002 Add the scenario-backed Trade Republic service with account, favorites, search, instrument, quote, candle, and indicator reads.
- [x] T003 Add process-local account and order state behind an atomic state lock.

## Phase 2: MCP server and tool contract (User Story 1 - P1)

**Independent Test**: Instantiate the scenario MCP, list and invoke all ten tools, and verify its input schemas match the normal factory.

- [x] T004 Refactor the normal server factory to lazily create the live service and accept an injected service while preserving the ten existing tool names and schemas.
- [x] T005 Add the separate scenario MCP entry point and script; always inject the local service.
- [x] T006 Implement order previews and local market/limit transitions, including cash, position, cost, and volume checks.
- [x] T007 Add a synthetic demo scenario with local candle data and identity metadata.
- [x] T008 Add MCP integration tests for both modes, inventory/schema parity, provenance, order transitions, reset, and no live service/network use.

## Phase 3: Blind agent and evaluation guide (User Story 2 - P1)

**Independent Test**: Validate the Claude profile and client MCP configuration; confirm its model, effort, neutral server, and exact tool allowlist.

- [x] T009 Configure the traderepublic_operator profile for Sonnet/medium and only the ten trade_republic tools.
- [x] T010 Document setup, blind/transparent behavior, auditability, data source, and limits of profitability claims.

## Phase 4: Isolation, composition, and verification (User Story 3 - P1)

**Independent Test**: Exercise invalid, unaffordable, wrong-currency, oversized-sell, duplicate-identity, concurrent, and restart cases; assert no production state changes.

- [x] T011 Add import/architecture checks and tests proving the simulator MCP path does not construct the live service, broker, client, or execution store.
- [x] T012 Run applicable test suite, Import Linter, project composition check, local scenario validation, MCP client checks, agent validation, and git diff review. Write the composition report.

## Phase 5: Repair blind result provenance and replay semantics

**Independent Test**: Call the blind news, company-context, and research-bundle tools with missing-source and real-source records, then submit a deferred order through the MCP server. Confirm simulator-only labels and evaluator replay scheduling are absent, real attribution and coverage gaps are retained, and the order remains visible through the ordinary open-order contract. Confirm transparent mode retains diagnostic metadata.

- [x] T013 [P] Add MCP contract regressions for blind research results with empty and populated dated records and deferred orders in `tests/test_traderepublic_sim_mcp.py`.
- [x] T014 Redact internal fixture-provider labels, local-fixture wording, and evaluator-only replay scheduling from blind results while preserving genuine source metadata in `tradingagents/simulated_traderepublic_service.py`.
- [x] T015 Run the full blind MCP tool-result contract and cross-boundary composition checks; record current Graphify impact and review `specs/039-traderepublic-mcp-simulation/composition-review.md`.

## Dependencies

- T001 blocks T002 and T007.
- T002 and T003 block T006.
- T004 and T005 block T008.
- T006 and T007 are prerequisites for T008 and the agent guide.
- T008 should pass before T009 is considered complete.
- T011 and T012 run after service and agent configuration are complete.
