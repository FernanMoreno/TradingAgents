# Implementation Plan: Isolated Trading Test and Simulation Lab

**Branch**: `038-trading-simulation-lab` | **Date**: 2026-12-07 | **Spec**: [spec.md](spec.md)

## Summary

Build an offline portfolio simulator that replays saved OHLCV files, computes decisions from visible history or recorded agent signals, models costs and next-bar fills, and reports portfolio returns. A separate explicit fetch command can create a locally cached historical dataset. Simulation runs never connect to Trade Republic or any data provider.

## Technical Context

**Language/Version**: Python 3.11+
**Primary Dependencies**: Python standard library for simulation; existing Typer CLI; existing `yfinance` dependency only for explicit data downloads
**Storage**: Scenario files and fetched candles in user-selected local directories; per-run artifacts in a dedicated output root, separate from `~/.tradingagents/execution`
**Testing**: Deterministic local CSV tests, a mocked yfinance provider, CLI validation, and no-network simulation boundary assertions
**Target Platform**: Local Linux/WSL project checkout
**Project Type**: Python CLI and test harness
**Constraints**: `sim run` reads only local files; `sim fetch` alone may make an explicit Yahoo Finance request; no live broker, browser session, credentials, or live execution database; deterministic replay and no look-ahead.
**Scale/Scope**: Versioned JSON scenarios, local multi-instrument simulated account, market/limit fill model, portfolio report, explicit historical-data fetch, built-in synthetic scenario, and tests.

## Proposed Design

- Add `tradingagents.simulation` and `cli/simulation_commands.py`; do not extend the signal-only `backtest.py` or use the production execution runner/store.
- Validate a versioned JSON scenario with initial cash/positions, favorites, local candle paths, strategy or recorded signals, fill assumptions, and fault injection.
- Replay bars in timestamp order. Strategies see history only through the current close; orders become eligible on a later bar. Support SMA crossover and imported timestamped buy/sell signals.
- Keep simulated account and order state in memory. Persist normalized events, fills, account history, provenance, metrics, and assumptions in a unique simulation run directory.
- Calculate portfolio value from cash and marked positions; report net return after commissions, spread, and slippage, alongside drawdown, exposure, fees, and trade counts.
- Add `sim fetch` as an explicit opt-in call to existing `yfinance`; save adjusted OHLCV CSV and a provenance sidecar with query, adjustment basis, fetch time, and content hash. `sim run` never refreshes data.
- Ship a synthetic example so validation and simulation work immediately without network access.

## Contracts and Boundaries

- `tradingagents.simulation` has no imports from broker, credential, browser, network dataflow, or execution-store packages.
- Scenario candle and signal paths resolve within the scenario directory. Unsupported keys/providers, URLs, and malformed inputs fail validation before replay.
- Only `sim fetch` talks to a provider. The downloader is injected in tests; replay is deterministic on the exact bytes saved locally.
- Strategy inputs are point-in-time: no future bar, final close, or later account state is visible to an earlier decision.
- Market orders fill at the next bar's open with configured costs. Limit fills require the next or later bar to reach the limit. Volume participation bounds partial fills; orders expire after a configured number of bars.
- Reports identify the data/price basis and simulated status. Adjusted Yahoo prices are research inputs, never Trade Republic quotes or fills.

## Validation Strategy

Use local fixtures and a mocked provider. Verify simulation does not fetch data, output remains separate from live execution state, and identical inputs produce byte-identical event/account outputs. Cover portfolio accounting, fees, no-look-ahead, limit/no-fill, partial fill, rejection, unknown outcome, malformed/stale data, insufficient capital/holdings, duplicate timestamps, fetch provenance, and CLI behavior. Run project tests and composition checks. Do not query or mutate a Trade Republic account.

## Risks

- Simplified fills can overstate real-world execution quality; assumptions must be explicit in every report.
- Yahoo adjusted historical prices are a research data basis and may not match the venue's executable prices; reports must disclose the source and adjustment mode.
- Historical strategy results can reflect data snooping; results are exploratory and do not promise future gains.
- The available Graphify snapshot predates the current Trade Republic subsystem and cannot establish current simulator dependencies.
