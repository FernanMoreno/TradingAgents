# Tasks: Isolated Trading Test and Simulation Lab

**Input**: [spec.md](spec.md), [plan.md](plan.md)

## Phase 1: Simulation contract and isolation (User Story 1 - P1)

- [x] T001 Verify the existing backtest, fake broker, CLI, execution store, and market-data seams against source; select the separate simulation package boundary.
- [ ] T002 Define and validate a versioned local JSON scenario schema for starting account, instruments/favorites, candle/signal files, strategy, fill model, and injected faults.
- [ ] T003 Add the isolated simulated portfolio, order state, and unique per-run output without touching live execution storage.
- [ ] T004 Keep the simulation import/runtime path independent of live broker, credentials, network and execution-store modules; make data fetching a separate opt-in command.

## Phase 2: Candle replay and simulated execution (User Story 2 - P1)

- [ ] T005 Implement point-in-time candle replay and deterministic SMA or recorded-signal decisions with no look-ahead.
- [ ] T006 Implement versioned market/limit fills, commissions, spread/slippage, volume-limited partial fills, expiry, and fault outcomes.
- [ ] T007 Add the explicit `tradingagents sim` CLI for validation, run, report, and `sim fetch` for historical input.
- [ ] T008 Write per-run event ledger, fills, account history, provenance, and portfolio metrics.

## Phase 3: Failure scenarios and usability (User Story 3 - P2)

- [ ] T009 Add local deterministic scenarios for malformed/stale data, rejection, partial fill, no-fill limits, and ambiguous simulated outcomes.
- [ ] T010 Document scenario format, data fetch/cache, commands, portfolio metrics, and limitations in a simulation quickstart.

## Phase 4: Verification and completion

- [ ] T011 Run focused fake-provider tests for isolation, determinism, look-ahead, portfolio accounting, fills, fault injection, fetching, and CLI behavior.
- [ ] T012 Run applicable architecture and composition checks, review the final diff, and record the Graphify refresh decision.

## Dependencies

- T001 precedes the final implementation layout and boundary.
- T002–T004 establish a validated, isolated account before replay.
- T005–T006 are prerequisites for T007–T009.
- T008 makes each run reproducible and inspectable before the quickstart is finalized.
- T011–T012 validate the composed CLI, replay, fake account, fetcher, and report path.
