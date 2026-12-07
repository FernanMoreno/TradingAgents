# Offline portfolio simulation

The simulator replays a versioned JSON scenario against local OHLCV files. It keeps cash, positions, fills, and portfolio history in a separate run directory. `sim run` does not read Trade Republic credentials, open a browser session, import a broker, or make network requests.

## Try the included example

From the `TradingAgents` directory:

```bash
tradingagents sim validate examples/simulation/demo.json
tradingagents sim run examples/simulation/demo.json --run-id demo-001
tradingagents sim report ~/.tradingagents/simulation-runs/demo-001
```

The example candles are synthetic. Each run writes `events.jsonl`, `fills.csv`, `portfolio.csv`, and `report.json`. The report shows net profit or loss after the configured costs, total return, maximum drawdown, realized and unrealized P&L, exposure, fees, and ending positions. The default output root is `~/.tradingagents/simulation-runs`; pass `--output-root` to choose another local directory. Run IDs are unique and an existing run is never overwritten.

## Fetch historical candles

Network access is available only through the explicit `fetch` command. It uses Yahoo Finance through the project's existing `yfinance` dependency, saves an adjusted OHLCV CSV and a `.metadata.json` sidecar, and refuses to overwrite an existing dataset.

```bash
tradingagents sim fetch AAPL MSFT --currency USD --start 2022-01-01 --end 2026-01-01 --interval 1d
```

The end date is exclusive. The default destination is `data_cache/simulation/`, which is ignored by Git. The metadata records the symbol, declared currency, date range, interval, adjustment mode, fetch time, and SHA-256 of the CSV. Yahoo's upstream `yfinance` project says its API is for personal research/educational use and asks users to review Yahoo's terms. See the [download API reference](https://ranaroussi.github.io/yfinance/reference/api/yfinance.download.html) and [project notice](https://github.com/ranaroussi/yfinance/blob/main/doc/source/index.rst).

To replay downloaded data, copy `examples/simulation/demo.json` to a new scenario beside the downloaded CSV files. Replace the `instruments` mapping with your symbols and local filenames, for example:

```json
"instruments": {
  "AAPL": {"candles": "AAPL_1d_2022-01-01_2026-01-01.csv", "currency": "USD", "favorite": true},
  "MSFT": {"candles": "MSFT_1d_2022-01-01_2026-01-01.csv", "currency": "USD", "favorite": true}
}
```

The simulator reads the saved CSV only. Re-fetching creates another data snapshot; an existing CSV is not refreshed in place.

## Scenario contract

- `schema_version`: currently `1`.
- `currency`, `initial_cash`, `initial_positions`, and `initial_prices`: all instrument prices must use the selected portfolio currency. An initial holding needs an explicit mark price. Currency conversion is not modeled, so instruments with another currency are rejected.
- `instruments`: canonical symbol to scenario-local candle file, required instrument currency, optional favorite flag, and optional signal file.
- `strategy`: `sma_crossover` with `fast_window`, `slow_window`, and fixed quantity, or `signals_csv` with one recorded action file per instrument. Signal CSV columns are `timestamp,action,quantity`; quantity is optional and defaults to the scenario quantity. Actions are `buy`, `sell`, or `hold`.
- `fill_model`: versioned fixed and variable commission, spread and slippage in basis points, maximum candle-volume participation, and maximum wait bars.
- `faults`: order numbers to reject or mark unknown, and timestamped candles to skip as stale.

The replay makes a decision at a candle close and first attempts the order on a later candle. Market orders fill at the next eligible open. Limit orders fill only if a later candle reaches the limit after configured spread/slippage costs. A volume participation cap can create partial fills. Buys cannot spend more cash than the simulated account has, and sells cannot exceed holdings. If several symbols submit buys for one timestamp, fills process in ascending symbol order; this deterministic priority is recorded in the report.

All candle and signal paths must remain inside the scenario directory. The schema rejects unknown fields such as live broker or network data-provider settings. Inputs are hashed into the report fingerprint. The portfolio time series includes a `START` row before the first candle.

## Importing agent decisions

An external agent can export one signal CSV per symbol and use `"type": "signals_csv"`. For example:

```csv
timestamp,action,quantity
2026-01-07,buy,10
2026-02-11,sell,10
```

Signals are matched only to timestamps present in that instrument's candles. The simulator does not call an LLM; this makes decision exports repeatable and lets the same orders be evaluated under different fee, spread, slippage, and liquidity assumptions.

## Claude simulation agent

The project subagent `trading_simulation_operator` is defined in `.claude/agents/`. It uses Claude Sonnet with medium effort to validate local scenarios, run the simulator, compare separate runs, and explain their reports. Its tool list excludes MCP tools; its instructions prohibit network fetches and all live Trade Republic access. Ask Claude Code: “Usa `trading_simulation_operator` para ejecutar y explicar `examples/simulation/demo.json`.”

The agent does not call an LLM once per historical candle. It uses the simulator's deterministic SMA strategy or documented local signal files, and it must not construct signals by looking at the complete historical period first.

## Reading the results

- `events.jsonl`: ordered decisions, submitted orders, fills, rejections, unknown results, cancellations, and stale-bar skips.
- `fills.csv`: quantity, execution price, fees, and spread/slippage cost for each fill.
- `portfolio.csv`: cash, market value, equity, realized/unrealized P&L, exposure, and positions at each replay timestamp.
- `report.json`: scenario/data fingerprints, strategy and fill assumptions, ending balances, net return, fees, drawdown, and injected faults. An injected unknown order outcome assumes no fill and does not retry automatically.

Yahoo adjusted prices are historical research data, not verified Trade Republic prices. Simulated fills do not reproduce venue spreads, queue priority, taxes, currency conversion, market impact, or every corporate action. Results describe only the supplied portfolio, historical window, strategy, and assumptions; they do not forecast future gains.
