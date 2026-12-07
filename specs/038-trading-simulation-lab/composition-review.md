# Composition Review: Isolated Trading Test and Simulation Lab

**Date**: 2026-12-07
**Verdict**: PASS WITH RISKS

## Changed subsystems

- `tradingagents.simulation`: scenario validation, isolated account, deterministic candle replay, order and fill lifecycle, and report persistence.
- `cli.simulation_commands` and `cli.main`: `sim validate`, `sim run`, `sim report`, and explicit `sim fetch` entry points.
- `cli.simulation_data`: opt-in Yahoo Finance download adapter with local CSV and provenance sidecar output.
- Package metadata, import contracts, README, simulation quickstart, and synthetic example.

## Neighboring paths reviewed

Reviewed the existing signal backtest and fake broker, CLI registration, production execution runner and store, Trade Republic adapter, market-data flows, and package scripts. The simulator owns its account and run directory; it does not reuse production execution persistence or instantiate a broker. The Graphify impact map identified stale historical paths; current boundaries were checked against source.

## Contracts and invariants checked

- Scenario files are versioned, reject unsupported settings, and resolve candle/signal paths inside the scenario directory.
- Replay uses local files only. The network library is imported lazily by the explicit fetch adapter.
- Orders become eligible only on a later candle, and recorded symbol ordering is deterministic when orders compete for cash.
- Runs use unique output directories and retain inputs, assumptions, events, fills, account history, and metrics.
- Instrument currency must match portfolio currency; FX conversion is not modeled.
- Simulation modules do not import execution, broker, network-dataflow, or Yahoo Finance packages.

## Checks and scenarios

- Full suite: `2372 passed, 2 skipped, 20 warnings, 116 subtests passed`.
- `ruff check` on simulation source, CLI adapters, and focused tests: passed.
- Import Linter: 3 contracts kept, 0 broken, including the offline-core boundary.
- `project-composition-check "$(cat .ai/project-name)"`: passed.
- `git diff --check`: passed.
- CLI smoke: validated the synthetic scenario, ran it, and read its report. The synthetic example ended at 10008.86 EUR from 10000 EUR after 1.06 EUR of fees; this is a fixture result, not historical performance.
- Focused composition coverage includes deterministic replay, delayed fills, partial fills, limit expiry, stale candles, multi-instrument accounting, cash contention, rejection/unknown outcomes, unsafe input rejection, currency matching, provider provenance, and CLI validation.

The provider was injected/mocked in tests; no live Yahoo request or Trade Republic account was used. HTTP contract tests are not applicable because this feature adds no HTTP service or separately deployed API.

## Failures found and resolved

An initial cash-contention test expected only one rejection while requesting more shares than the account could afford. The engine correctly partially filled the first order and rejected its remaining quantity on a later candle. The test quantity was narrowed to isolate deterministic symbol priority, and the focused test and full suite then passed.

## Residual risks and Graphify decision

- The real Yahoo Finance request path was not exercised; provider response shapes can change. Fetch tests use the injected provider seam.
- Yahoo adjusted candles are not executable Trade Republic quotes. Fill logic remains a simplified research model without FX conversion, taxes, corporate-action cash legs, exchange queue priority, or live reconciliation.
- Two unrelated optional tests were skipped: Bedrock coverage lacks `langchain_aws`, and the DeepSeek live call lacks an API key.
- Graphify was not regenerated: its configured interpreter is unavailable and `graphify-out/` is untracked workspace content. The existing snapshot is stale; retain it and refresh when its environment is restored.

## Final verdict

**PASS WITH RISKS**. Offline replay, deterministic portfolio accounting, explicit fetch separation, and CLI integration pass the available tests and architecture checks. The remaining risks are documented data-provider and simplified-fill limitations.
