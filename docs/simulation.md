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

`tradingagents-traderepublic-sim-mcp` exposes the same sixteen `tr_*` names and input schemas as the Trade Republic MCP, including the shared cancellation request tool. It has two views over the same isolated local service:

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

The Claude profile `traderepublic_operator` uses Sonnet at medium effort and allowlists only the Trade Republic tools from `trade_republic`. It receives no shell, browser, or live-server tools. The MCP schemas and the CLI service contracts are model-agnostic: Codex, Claude, OpenCode, and other MCP clients can use the same operations. The repository's default MCP demo remains visibly labeled for contract testing.

The current private evaluation scenario uses public, adjusted Yahoo Finance candles for SAP and ASML, €10,000 starting cash, and no initial holdings. It remains a fixed placeholder scenario and does not import the live account balance or favorites. Fresh local MCP processes using the current source and file-backed session read the live account and favorites successfully. The Codex MCP entry has been re-registered with an explicit workspace `PYTHONPATH`; the tool transport attached to the current Codex session still reports `Transport closed` and needs the Codex host to reload. The CSV metadata records the actual market-data provider and adjustment basis for the human reviewing the experiment.

The standalone MCP command still starts one in-memory account at a fixed scenario time and fills marketable requests against that quote. The agent evaluator below starts a fresh isolated MCP for each review date, carries the same account state between dates, and fills new orders only on a later candle.

## Fetch historical candles

Network access is available only through the explicit `fetch` command. It uses Yahoo Finance through the project's existing `yfinance` dependency, saves an adjusted OHLCV CSV and a `.metadata.json` sidecar, and refuses to overwrite an existing dataset.

The downloader omits provider rows whose OHLC values contradict the candle bounds (for example, `close > high`) and records their timestamps in `rejected_invalid_ohlc_rows` in the sidecar. The CLI reports how many rows it skipped. Review that list before using a downloaded scenario; it preserves the source defect instead of repairing prices by assumption.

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

The repository profile traderepublic_operator uses Claude Sonnet with medium effort and allowlists only the shared tools from the neutral trade_republic server. It has no shell, browser, or live-server tools. For an active portfolio-management mandate, it analyzes the account and favorites, previews justified orders, submits them through the configured server, then checks the returned order and account state. A cancellation request affects only the local simulated order book in blind mode. An analysis-only request does not submit orders.

This profile and the chronological `evaluate-agent` runner currently use Claude Code, but the account, research, decision-journal, order, and cancellation contracts live in the shared MCP service and CLI. Another model or MCP runtime can use those same tool schemas without Claude memory or Claude-specific state.

The owner knows this is an evaluation even though the agent does not. The neutral server is registered in the local client configuration to the scenario-backed MCP process. Review that configuration and the local scenario to audit the data and order state. Keep the existing live server under its separate name. Setup details are in [the blind evaluation quickstart](../specs/039-traderepublic-mcp-simulation/quickstart.md).

The standalone neutral MCP can still be used for a single scenario snapshot. `evaluate-agent` is the separate chronological mode: it invokes the same operator repeatedly, preserves the simulated account, and measures the resulting portfolio through later candles. Its cadence and step limit are configurable; it does not call the model on every candle unless configured to do so.

## Chronological agent evaluation

`tradingagents sim evaluate-agent` currently replays Claude decisions through the same sixteen Trade Republic MCP tools while an external evaluator advances the account through local candles. The default 220-bar warm-up gives 200-session indicators time to populate in short scenarios. When the scenario already has a long pre-evaluation history, set `--warmup-bars 0` and choose `--start-date` to keep that earlier history available to the tools without delaying the first portfolio decision. Defaults are Sonnet, medium effort, five bars per review, ten reviews, 220 warm-up bars, and a $2 total model budget:

```bash
tradingagents sim evaluate-agent path/to/scenario.json \
  --model sonnet --effort medium --warmup-bars 220 --every-n-bars 5 --max-steps 10 \
  --max-budget-usd 2 --run-id sonnet-medium-pilot
```

The runner uses Claude Code's strict MCP config with only the local `trade_republic` server. It disables built-in tools, removes Trade Republic/Alpaca session variables from the child process, and sets a remaining per-call cost cap. No live broker, filesystem, browser, or network research tool is available to the agent. Its MCP responses do not disclose the simulation label. The evaluator's private clock is applied inside the service; an attempted later `company_context` date is clamped back to the current review.

FreeHand is not used by this runner. Its unrestricted shell can access the host's files, environment, and network, so it is incompatible with a process that may have Trade Republic session credentials. A disposable research VM could be evaluated separately, but the live operator remains on the restricted MCP allowlist. See the [FreeHand security notes](https://github.com/microsoft/FreeHand#security).

Each review after the first receives the prior model decisions in chronological order, capped at 4,000 characters per decision. The prompt tells the agent to re-check earlier theses and invalidation levels against current data. The trace stores a SHA-256 for each complete evaluator prompt, so context changes are auditable without duplicating all prompt text in the report.

Both `tr_candles` and `tr_analyze` accept `1d`, `5d`, `1m`, `3m`, `1y`, `5y`, or `max`. The live adapter implements `5y` by requesting Trade Republic's `max` range and clipping locally; the blind adapter clips its scenario data at the evaluator's review time. Responses identify `requested_range`, `first_timestamp`, and candle count so the agent can distinguish a five-year request from five years of actual coverage. `close_200_sma` is not meaningful with fewer than 200 sessions.

The scenario's optional `research.items` can provide dated local evidence. Supported kinds are `news`, `filing`, `fundamental`, `macro`, and `coverage_gap`. For historical steps, only `vintage: "point_in_time"` records whose publication/observation **and** retrieval timestamps are at or before the review date are shown. `current_snapshot`, `unknown` vintage, undated, or later-retrieved records are withheld. News text is returned as untrusted evidence. Current company profiles are explicitly withheld. Empty results mean coverage is unknown, not that no news existed.

Each accepted order is staged with no same-candle fill. The evaluator applies the scenario's next-candle market/limit fill rules, participation cap, commission, spread and slippage, and carries cash, positions, average costs, pending orders, and order history forward. At the end it writes `report.json`, `decision_trace.json`, `events.jsonl`, `fills.csv`, and `portfolio.csv`. The report includes net return, fees, turnover, exposure, drawdown, annualized risk metrics when enough observations exist, model cost, cash baseline, and an equal-weight buy-and-hold baseline with the same configured transaction costs.

Use a sufficiently long scenario with trustworthy dates, corporate-action handling, and point-in-time news/filing fixtures. Small synthetic examples are for wiring checks only. The model's reported spend must be available to enforce the total cap; if a runner returns no cost, the evaluator stops making further calls. A higher historical return than a baseline does not establish future profitability.

### Earlier single-snapshot wiring check (2026-12-08)

Claude Sonnet 5.5 at medium effort completed the isolated MCP-only run after Claude Code login. The agent inspected the synthetic account, favorites, quotes, candles, and indicators, then chose to hold cash. ASML was about 13% below its 50- and 200-session averages with roughly 5% ATR; SAP was below its 10-session EMA and 50-session average, with MACD below its signal. Both last bars had low volume (about 29% of ASML's and 18% of SAP's prior 20-session median), and the data timestamp was 2026-12-07 00:00 UTC. The agent judged those conditions too weak for a moderate-risk, three-month entry. It did not call preview or request-order, so no broker or risk gate rejected it. A separate read-only preview of 12 SAP shares passed the simulator risk gate and created no order. The simulated account remained at €10,000 cash with no P/L; this run measured no profitability. The first run exposed missing indicator names in the tool description; those names were added before the second run. The second run also revealed MFI had been exposed on a 0–1 scale; the adapter and tool description now use 0–100, but the agent said it did not rely on MFI and the evaluation was not repeated after that correction.

## Reading the results

- `events.jsonl`: ordered decisions, submitted orders, fills, rejections, unknown results, cancellations, and stale-bar skips.
- `fills.csv`: quantity, execution price, fees, and spread/slippage cost for each fill.
- `portfolio.csv`: cash, market value, equity, realized/unrealized P&L, exposure, and positions at each replay timestamp.
- `report.json`: scenario/data fingerprints, strategy and fill assumptions, ending balances, net return, fees, drawdown, and injected faults. An injected unknown order outcome assumes no fill and does not retry automatically.

Yahoo adjusted prices are historical research data, not verified Trade Republic prices. Simulated fills do not reproduce venue spreads, queue priority, taxes, currency conversion, market impact, or every corporate action. Results describe only the supplied portfolio, historical window, strategy, and assumptions; they do not forecast future gains.

### Chronological Sonnet medium pilots (2026-12-08)

These runs used the private local scenario with €10,000 cash, no starting positions, and only the SAP and ASML favorites. The two stock histories are Yahoo Finance adjusted daily OHLCV from 2010-01-04 through 2026-12-04. Three malformed OHLC rows per symbol were skipped and their timestamps remain in the data sidecars. Neither run had point-in-time news, filing, fundamental, or macro fixtures (`research_fixtures.count = 0`).

| Run | Window / reviews | Orders / fills | Agent return | Cash baseline | Equal-weight SAP/ASML | Max drawdown | Model cost |
|---|---:|---:|---:|---:|---:|---:|---:|
| `sonnet-medium-2024-2026-range-fix-20261208` | 2024-06-03–2026-12-04 / 13 | 3 / 1 | −1.617% | 0.000% | +29.4479% | 5.6983% | $1.4658 |
| `sonnet-medium-memory-2024-2025-20261208` | 2024-06-03–2025-03-31 / 5 | 1 / 0 | 0.000% | 0.000% | +6.9584% | 0.0000% | $0.7393 |

The first pilot predates the carry-forward memory fix. It bought four SAP shares once; its two earlier limit orders expired without fills. After fees and modeled spread/slippage it ended at €9,838.30, while equal-weight buy-and-hold ended at €12,944.79. The second pilot verifies the continuity change: later prompts received earlier model responses, and Sonnet checked the prior SAP limit order and its invalidation context. That one order expired without a fill, so the account ended at €10,000. These results show the memory path works; they do not show improved returns.

Both pilots reviewed only every 50 daily bars, roughly every two to three months, and saw only two technology stocks. They demonstrate that the agent can inspect multi-year indicators and dated local fixtures, manage an isolated order book, and retain prior thesis text. They are too sparse and narrow to evaluate a repeatable strategy. In particular, the agent itself reported low confidence because its historical news and company evidence were absent. The live Yahoo news adapter is not an archival feed. Alpha Vantage documents `NEWS_SENTIMENT` time filters for historical windows, but marks the endpoint as premium; these runs did not use that service or any API key ([Alpha Vantage documentation](https://www.alphavantage.co/documentation/#news-sentiment)).

For a stronger experiment, prepare point-in-time research fixtures for the chosen universe, include a broader and less correlated set of favorites, and run more frequent reviews (for example `--every-n-bars 5` or `20`) across multiple market regimes. Keep the current fixed scenario separate from the live account: it does not import current balances or reconstruct historical holdings. A useful outcome is a comparison against cash and passive benchmarks with the same dates and costs, not a single profitable run.
