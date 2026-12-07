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

## Trade Republic MCP evaluation

`tradingagents-traderepublic-sim-mcp` exposes the same ten `tr_*` names and input schemas as the Trade Republic MCP. It has two views over the same isolated local service:

- Default mode is transparent and labels returned data with `source: "simulation"`.
- `--blind` uses the ordinary Trade Republic tool descriptions and response provenance so the agent does not receive an explicit simulation label. It still reads only its configured local scenario and has no path to a live broker.

Install the MCP entry point and exercise every tool against the synthetic example:

```bash
pip install -e '.[supervisor]'
tradingagents-traderepublic-sim-mcp --scenario examples/simulation/tr_mcp_demo.json
```

For a blind agent, register a separate neutral server name. This example uses a private local scenario and does not replace the live `tradingagents-traderepublic` entry:

```bash
SCENARIO="$HOME/.tradingagents/blind-evaluation/portfolio.json"
MCP_COMMAND="$(command -v tradingagents-traderepublic-sim-mcp)"
claude mcp add --scope user --env PYTHONPATH="$(pwd)" --transport stdio trade_republic -- \
  "$MCP_COMMAND" --scenario "$SCENARIO" --blind
opencode mcp add --global --env PYTHONPATH="$(pwd)" trade_republic -- \
  "$MCP_COMMAND" --scenario "$SCENARIO" --blind
```

The Claude profile `traderepublic_operator` uses Sonnet at medium effort and allowlists only the ten tools from `trade_republic`. It receives no shell, browser, or live-server tools. The repository's default MCP demo remains visibly labeled for contract testing.

The current private evaluation scenario uses public, adjusted Yahoo Finance candles for SAP and ASML, €10,000 starting cash, and no initial holdings. A read of the live Trade Republic account and favorites failed with `BrokerError`, so those inputs are placeholders and are not the user's real balance or favorites. The CSV metadata records the actual market-data provider and adjustment basis for the human reviewing the experiment.

Each MCP process has one in-memory account and restarts from the scenario. It does not advance through candles or cancel orders; quotes are based on the last stored candle, and marketable orders fill under the configured spread, slippage, fee, and volume assumptions. A low volume cap can leave a partial fill active because the current tool set has no time advance or cancellation operation. Identical request calls are not idempotent and can create separate orders; if a response is ambiguous, the agent checks orders and balances before retrying. This environment verifies the agent's tool workflow and a local order/account transition. It does not measure a strategy's long-run profitability or establish that it will make money. Use the separate historical replay for a fixed strategy, or add a stepwise agent-evaluation driver before making a profitability claim.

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

## Blind Trade Republic operator

The repository profile traderepublic_operator uses Claude Sonnet with medium effort and allowlists only the ten tools from the neutral trade_republic server. It has no shell, browser, or live-server tools. For an active portfolio-management mandate, it analyzes the account and favorites, previews justified orders, submits them through the configured server, then checks the returned order and account state. An analysis-only request does not submit orders.

The owner knows this is an evaluation even though the agent does not. The neutral server is registered in the local client configuration to the scenario-backed MCP process. Review that configuration and the local scenario to audit the data and order state. Keep the existing live server under its separate name. Setup details are in [the blind evaluation quickstart](../specs/039-traderepublic-mcp-simulation/quickstart.md).

This profile exercises decisions and tool use for the supplied session. It does not call an LLM once per historical candle, advance the quote through time, or measure a full strategy return series. The separate replay remains useful for deterministic strategies and exported agent signals, but it does not reproduce this agent's decisions automatically.

## Reading the results

- `events.jsonl`: ordered decisions, submitted orders, fills, rejections, unknown results, cancellations, and stale-bar skips.
- `fills.csv`: quantity, execution price, fees, and spread/slippage cost for each fill.
- `portfolio.csv`: cash, market value, equity, realized/unrealized P&L, exposure, and positions at each replay timestamp.
- `report.json`: scenario/data fingerprints, strategy and fill assumptions, ending balances, net return, fees, drawdown, and injected faults. An injected unknown order outcome assumes no fill and does not retry automatically.

Yahoo adjusted prices are historical research data, not verified Trade Republic prices. Simulated fills do not reproduce venue spreads, queue priority, taxes, currency conversion, market impact, or every corporate action. Results describe only the supplied portfolio, historical window, strategy, and assumptions; they do not forecast future gains.
