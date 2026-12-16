# Tasks: Use Private Trade Republic Session in MCP

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md), [contracts/traderepublic-file-session.md](contracts/traderepublic-file-session.md)

## Phase 1: Foundational session contract

- [x] T001 [US1] Add tests for loading an existing file-backed session without a phone and rejecting phone-less account-keyed sessions in `tests/test_traderepublic_session.py`.
- [x] T002 [US1] Add tests that a phone-less file session cannot start a login request and that normal phone-backed login validation remains intact in `tests/test_traderepublic_session.py`.

## Phase 2: User Story 1 - Reuse the private session from the live MCP (Priority: P1)

**Goal**: Account and favorites tools can construct the live client from the owner-only file session without requiring the phone in the MCP environment.

**Independent Test**: Unit tests prove a valid file session is loaded without a phone; missing or unsafe files still fail closed.

- [x] T003 [US1] Support an optional phone only for `FileSessionStore`, introduce a stable internal file-session key, and keep phone use required for login in `tradingagents/execution/broker/traderepublic/client.py`.
- [x] T004 [US1] Add tests for live broker construction with a file-backed session and no phone, plus missing-session failure, in `tests/test_traderepublic_broker_session.py`.
- [x] T005 [US1] Make `TradeRepublicBroker._default_client` select the store before applying phone requirements and permit no-phone construction only for a valid file session in `tradingagents/execution/broker/traderepublic/broker.py`.
- [x] T006 Run focused session and broker tests in `tests/test_traderepublic_session.py` and `tests/test_traderepublic_broker_session.py`; confirm test output contains no session cookie or account value.

## Phase 3: User Story 2 - Keep sign-in details private (Priority: P1)

**Goal**: All requested live MCP clients use the same private session path without storing the phone; simulation entries remain untouched.

**Independent Test**: Parse each global client configuration, confirm live entries have only file-store settings, and compare simulation entry structures before and after the edit.

- [x] T007 [US2] Update the Codex live MCP entry with file-store selection and the private WSL session path in `/home/felni/.codex/config.toml`.
- [x] T008 [US2] Update the Claude live MCP entry with file-store selection and the private WSL session path in `/home/felni/.claude.json`.
- [x] T009 [US2] Update the OpenCode live MCP entry with file-store selection and the private WSL session path in `/home/felni/.config/opencode/opencode.json`.
- [x] T010 [US2] Document file-backed live MCP setup without phone persistence in `docs/execution.md`.
- [x] T011 [US2] Verify that the simulation entries in Claude and OpenCode retain their original commands and settings and that no client config contains phone, PIN, OTP, or cookie values in `/home/felni/.claude.json` and `/home/felni/.config/opencode/opencode.json`.

## Phase 4: Verification and composition

- [x] T012 Run Trade Republic MCP tests, the applicable project test suite, Ruff, Import Linter, and `project-composition-check` against `TradingAgents`.
- [x] T013 Review source, global configuration, and documentation diffs; record the Graphify availability and impact in `specs/040-traderepublic-file-session/graphify-impact.md`.
- [x] T014 After successful CLI authentication and restarting MCP hosts, call account snapshot and favorites; record only success/failure and confirm session details and account values are absent from verification logs.

## Phase 5: User Story 3 - Normalize current Trade Republic responses (Priority: P1)

**Goal**: Account and favorites reads accept the currently observed private API response shapes without inventing cash or portfolio values.

**Independent Test**: Provider fixtures cover list-shaped cash, `availableCash`, category-grouped portfolio rows, and flattened watchlist instrument keys; ambiguous rows fail closed.

- [x] T015 [US3] Add failing provider tests for list-shaped total/available cash, category-grouped positions, dotted watchlist instrument fields, and ambiguous-cash rejection in `tests/test_traderepublic_provider.py`.
- [x] T016 [US3] Add a read-only `availableCash` query to `TradeRepublicClient` in `tradingagents/execution/broker/traderepublic/client.py`.
- [x] T017 [US3] Normalize current cash and portfolio category payloads in `tradingagents/execution/broker/traderepublic/provider.py`, preserving strict currency/account matching and fail-closed behavior.
- [x] T018 [US3] Normalize dotted `core.*` instrument fields while retaining nested payload support in `tradingagents/execution/broker/traderepublic/provider.py`.
- [x] T019 [US3] Run focused provider/session/MCP tests and a sanitized live read after CLI authentication is confirmed and the MCP host reloads configuration.

## Phase 6: User Story 4 - Run service operations outside the MCP event loop (Priority: P1)

**Goal**: The live Trade Republic broker and the lock-protected simulator can execute their synchronous service methods through FastMCP without nesting event loops.

**Independent Test**: An MCP tool backed by a test service verifies its call occurs outside the caller's asyncio loop; a fresh live MCP read returns account and favorites successfully.

- [x] T020 [US4] Add a failing MCP regression test proving synchronous service calls currently run on the active event-loop thread in `tests/test_traderepublic_mcp.py`.
- [x] T021 [US4] Run all shared MCP service methods through `asyncio.to_thread` while preserving sanitized errors in `tradingagents/traderepublic_mcp_tools.py`.
- [x] T022 [US4] Verify live account/favorites MCP calls with the current file session and rerun simulated MCP concurrency/state tests.

## Phase 7: User Story 5 - Refresh restored sessions before first use (Priority: P1)

**Goal**: Each new client verifies its persisted session with Trade Republic's web-session refresh before reading or trading.

**Independent Test**: A persisted fixture session calls the refresh endpoint before the account endpoint and saves updated cookies only after a successful refresh.

- [x] T023 [US5] Add a failing test that a restored session is refreshed before the first account read in `tests/test_traderepublic_session.py`.
- [x] T024 [US5] Make restored sessions start with unknown freshness so the existing refresh path validates them before first use in `tradingagents/execution/broker/traderepublic/client.py`.
- [x] T025 [US5] Rerun focused session, live MCP, and simulation MCP tests after restored-session refresh behavior changes.

## Phase 8: Current live portfolio currency and launcher propagation

**Goal**: Preserve valid live positions when Trade Republic omits the currency for `averageBuyIn`, use only unambiguous instrument currency, and load the authorized file-backed session through the live MCP launcher.

**Independent Test**: A live-shaped provider fixture returns a position with `netSize` and currencyless `averageBuyIn` without inventing an average price; a launcher test preserves the configured private session-file path while dropping client API credentials.

- [x] T026 Add provider regression fixtures for ambiguous and consistent instrument/listing currency metadata around currencyless `averageBuyIn` in `tests/test_traderepublic_provider.py`.
- [x] T027 Preserve position and quantity; use explicit currency or complete, consistent listing metadata, otherwise leave `average_price` unavailable in `tradingagents/execution/broker/traderepublic/provider.py`.
- [x] T028 Add the private session-file path to the MCP launcher's allowlisted broker environment and cover propagation in `tests/test_agent_client_isolation.py`.
- [x] T029 Configure the project live MCP entries to use the same owner-only session file; leave simulation configuration unchanged.
- [x] T030 Re-run focused tests and a sanitized real account snapshot through the restored file session.

## Verification record (2026-12-08)

- Focused Trade Republic session, broker, client, provider, market-data, live MCP, and simulation MCP tests after the MFI scale regression test: **40 passed**.
- Ruff, Import Linter, and `project-composition-check`: **passed**.
- Full suite with project and optional MCP dependencies installed in the temporary test venv: **2398 passed, 4 failed, 2 skipped, 116 subtests passed**. The four failures are existing post-fill cases with a hard-coded trade date of 2026-10-01; the current date is 2026-12-08, so the risk gate rejects those stale intents. No Trade Republic test failed.
- The local live MCP account and favorites calls succeeded after the saved session was refreshed. A fresh stdio client using the configured Codex command/environment also succeeded. The tool transport already attached to this Codex session returns `Transport closed`; re-registering the MCP with explicit workspace `PYTHONPATH` did not reconnect that running session. OpenCode currently reports its live/simulation servers connected. A Codex host reload remains necessary to verify the attached tool.
- Two isolated blind evaluations ran with Claude Sonnet 5.5 at medium effort after Claude Code login. The second completed in 12 turns, placed no orders, and ended with the synthetic €10,000 cash balance unchanged. The agent cited trend/volatility conflicts and low-volume stale bars. A separate read-only preview for a plausible SAP size passed the risk gate with no order created, so the agent's no-trade outcome was not a simulator rejection. The run produced no P/L and cannot establish profitability. The MFI output was normalized from 0–1 to the standard 0–100 scale after the evaluation; the agent had not relied on it.

## Verification record (2026-12-16)

- Provider, launcher, and operator regression tests: **19 passed**. Full suite: **1878 passed**.
- Ruff, Import Linter, `project-composition-check`, 4 architecture contracts, and 24 outer tests: **passed**. Composition fork: **1874 passed, 4 deselected**.
- Read-only API calls used the owner-only session file (`0600`); no order or cancellation was sent. An earlier snapshot had 2 positions. Follow-up account snapshots returned `categories: []` three times; a direct WebSocket subscription returned one empty portfolio event. The final service read returned 0 positions and 0 orders. No balances or identifiers were logged.
- Chrome DevTools opened `app.traderepublic.com/login`; it showed a phone field and login flow, with no portfolio request or authenticated payload. A separate authenticated API instrument read had `notionalCurrency: null`, mixed listing currencies, and no exchange IDs on listing rows. This confirms the provider must leave average price unset when currency cannot be mapped safely.

## Dependencies

- T001 and T002 precede T003.
- T004 precedes T005.
- T003 and T005 precede T007 through T010.
- T011 follows client configuration updates.
- T012 and T013 follow implementation and configuration updates.
- T014 depends on MCP hosts restarting with the updated configuration.
- T015 precedes T016 through T018.
- T016, T017, and T018 precede T019.
- T020 precedes T021, and T021 precedes T022.
- T023 precedes T024, and T024 precedes T025.
- T026 precedes T027; T028 and T029 must complete before T030.

## Implementation Strategy

1. Establish the session contract with tests before changing behavior.
2. Implement phone-less file-session loading while retaining keyring and login requirements.
3. Configure only live MCP entries; preserve all simulation configuration.
4. Run automated gates, inspect the diff, restart MCP clients, and then verify the two live reads.
