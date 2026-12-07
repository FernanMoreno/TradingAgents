# Research: Isolated Trading Test and Simulation Lab

## Existing project direction

`tradingagents/backtest.py` explicitly evaluates decision quality and says it does not simulate portfolio execution. `FakeBroker` is in-memory and can accept deterministic fill timestamps, but it does not model fees, slippage, or portfolio histories. The production runner uses `ExecutionStore`; simulation must not call it. `cli.main` currently registers execution and Trade Republic sub-apps; a separate `cli/simulation_commands.py` can be mounted without calling either broker.

The repository already has `yfinance` as a runtime dependency. The official `yfinance.download` reference documents start/end dates, intervals, and `auto_adjust`; it notes that intraday downloads have time-range limits. The upstream project says its library is not affiliated with Yahoo and that the Yahoo Finance API is intended for personal use; users should check Yahoo's terms. Sources: [yfinance API reference](https://ranaroussi.github.io/yfinance/reference/api/yfinance.download.html) and [yfinance project notice](https://github.com/ranaroussi/yfinance/blob/main/doc/source/index.rst).

## Architecture decision

Create an independent `tradingagents.simulation` package using the standard library only. Do not reuse the existing network dataflows, `FakeBroker`, production execution runner, `ExecutionStore`, or Trade Republic adapter. A separate CLI subcommand performs optional historical downloads and stores adjusted OHLCV locally with query/provenance/hash metadata. Replays consume the saved bytes only and identify their Yahoo adjusted-price basis in reports.

## Durable-knowledge decision

The registered project knowledge contains old paper-evaluation gates from the Alpaca-era design. Do not import those thresholds as current requirements. Reuse the durable points that simulation must be isolated, reports must be evidence-backed, and agreement or past returns do not guarantee future outcomes. No new Obsidian note is needed; the tested contract belongs in this feature spec and source.

## TDD decision

New behavior spans CLI, scenario validation, replay timing, fill simulation, state isolation, reporting, and optional fetch. Write fake-provider tests first for strict local validation, deterministic replay, next-bar fills, account accounting, and report outputs. Keep the yfinance adapter behind an injectable downloader and test it with a fake DataFrame; never make tests or `sim run` hit the network. The simulator package's standard-library-only imports establish the no-live/no-network runtime boundary.
