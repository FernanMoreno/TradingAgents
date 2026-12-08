# Graphify impact: Research-Driven Trade Republic Trading Agent

## Graph generation

Graphify was run on an isolated source snapshot after implementation. The latest code-only graph contains 6,508 nodes and 20,882 edges across 361 Python files. It is stored under `/tmp/tai-graphify-output/graphify-out/graph.json`; the pre-existing repository `graphify-out/` was left untouched. Graph extraction excludes docs and the ignored `.agents/` tree, so this report combines graph edges with direct source inspection.

## Source-verified flow

```text
CLI `sim evaluate-agent`
  -> run_agent_evaluation
     -> load_scenario (strict local candles and dated research fixtures)
     -> private per-step order/state files
     -> ClaudeCodeRunner
        -> `claude --print --restricted`
        -> strict MCP config: only local `trade_republic`
        -> no built-in tools; only allowlisted `tr_*` tools
           -> create_simulation_server
              -> SimulatedTradeRepublicService(as_of, carried state, defer_fills)
              -> shared MCP tool factory (`tradingagents/traderepublic_mcp_tools.py`)
     -> evaluator processes prior-bar orders and configured costs
     -> report, trace, events, fills, equity curve

Live Trade Republic CLI/MCP
  -> TradeRepublicService
     -> TradeRepublicProvider / TradeRepublicBroker
     -> read-only Yahoo news/company context + existing manual-approval order queue
```

Graphify directly connected `run_agent_evaluation` to `ClaudeCodeRunner`, `_fill_one`, `_benchmark`, `load_scenario`, and its evaluator tests. It connected `ClaudeCodeRunner` back only to the evaluator and tests. The graph links `SimulatedTradeRepublicService` with the blind MCP factory and simulator tests, and `TradeRepublicService` with the live MCP/CLI and its tests. Source inspection confirms these paths and their configuration boundaries.

## Contracts and invariants checked

- **Clock and market data:** the evaluator supplies each `as_of`; simulation quote/candle/research methods filter future observations. Historical indicator `calculated_at` uses that same evaluator time. `5y` is a shared MCP range, mapped to live broker `max` then clipped locally; blind candles are clipped against their review date. Responses include requested range and actual coverage. A 200-session indicator is not interpreted when fewer than 200 candles exist.
- **Research provenance:** blind mode reads scenario-local `point_in_time` items only when publication/observation and retrieval timestamps are at or before `as_of`. The private pilot scenario has no research fixtures, so news/fundamental absence remains an explicit coverage gap.
- **Account state and fill order:** cash, positions, average costs, open orders, and order numbering are restored between MCP processes. Orders are staged at decision close and can first fill on a later candle. The evaluator alone owns settlement, fees, spread/slippage, volume participation, and report equity.
- **Process/tool boundary:** Claude receives one local server, no built-in shell/browser/filesystem tools, and no inherited Trade Republic/Alpaca session variables. The simulator imports no live broker/execution path and cannot fetch research over the network. Each later evaluation prompt carries dated prior model responses, tells the agent to re-check invalidations, and records a prompt hash.
- **Live order boundary:** shared research tools are read-only. Live requests still enter the configured manual-approval queue and retain the existing preview/risk checks.
- **Historical data quality:** `sim fetch` skips OHLC rows where high/low conflict with open/close and records rejected timestamps in its metadata; it never invents replacement prices.
- **Budget and persistence:** model spending is accumulated; an unknown model cost stops subsequent calls. Run output is written separately with a data fingerprint, tool hashes, model response, fills, and portfolio history.

## Architecture and composition checks

- Import Linter: 4 contracts kept, 0 broken, including simulation isolation from network/broker/production execution.
- Composition check: `project-composition-check tai` passed.
- Focused Trade Republic, simulation, research, and evaluator tests: 101 passed.
- Ruff: passed. `compileall` from the repository root: passed.
- Both Sonnet-medium runs used the real local MCP subprocess and the historical SAP/ASML scenario. The 13-review pilot (before carry-forward memory) returned −1.617%, versus +29.4479% for equal-weight buy-and-hold; it submitted three orders and filled one. The five-review memory pilot returned 0%, versus +6.9584% buy-and-hold; its single limit order expired without a fill. Model costs were $1.4658 and $0.7393, respectively.
- The second pilot's later response explicitly checked the prior SAP limit order, its expiration, and earlier invalidation levels. Its decision trace records a SHA-256 for each complete evaluator prompt. This validates context continuity, not an improvement in investment results.

## Composition review report

- **Changed subsystems:** scenario parsing, simulated Trade Republic service, shared/live MCP tools, live market-data range handling, explicit Yahoo candle fetch, chronological evaluator, Claude runner, CLI, research adapters, operator instructions, workspace market-analysis skill, and simulation/execution docs.
- **Neighbors reviewed:** Trade Republic provider/client, execution gate and approval queue, dataflow indicator calculation, deterministic simulation engine, scenario file validator, evaluator CLI, and Claude subprocess configuration.
- **Composition scenarios exercised:** exact live/blind tool-schema parity; all twelve tools against local fixtures with network denied; future candle and research withholding; 5y history through live max mapping and blind local clipping; 200-session indicators; staged order persistence and next-candle fills; runner receives only the blind server and no session credential; prior decisions reach the next prompt with a stable date and audit hash; invalid Yahoo OHLC input is excluded and recorded.
- **Contract tests:** shared MCP schema/behavior and scenario/evaluator tests apply; no separate Pact-style deployment contract is relevant because live and blind tools are instantiated in-process from the same factory.
- **Real dependencies:** the actual private historical dataset was fetched through the project Yahoo adapter and the blind pilot uses the real local MCP subprocess. No live Trade Republic order/session was used.
- **Failures/root causes:** initial blind run showed that the model's natural `5y` request was rejected by the simulator (and unsupported by the live adapter), while the MCP schema did not enumerate valid ranges. The pilot also began with only ~50 dated candles, too few for a 200-session average. A Yahoo snapshot included contradictory OHLC rows. The first chronological pilot also showed that fresh Claude invocations forgot prior invalidation levels. Fixes now map `5y` to broker `max` plus local clipping, expose enumerated ranges/coverage, default warm-up to 220 bars, record skipped invalid OHLC timestamps, and pass forward dated prior decisions with prompt hashes.
- **Measured pilot results:** the agent did not outperform the passive favorite-stock benchmark in either run. The first run ended at €9,838.30 from €10,000 after one four-share SAP fill; its maximum drawdown was 5.6983%. The second ended at €10,000 with no fills. These small, overlapping experiments are not proof that the strategy will lose or win in future periods.
- **Residual risks:** Yahoo adjusted candles are not verified Trade Republic execution prices; six malformed OHLC rows across the two data files were skipped. Historical scenario research fixtures are empty, leaving news, filings, company fundamentals, and macro evidence unavailable in the replay. The pilot's two favorite stocks make a narrow, technology-heavy universe, and decisions came only every 50 sessions (roughly two to three months). These experiments do not establish a repeatable edge. Real-network login/session expiry and live provider availability were not part of this test.
- **Final verdict:** PASS WITH RISKS. The evaluator's research and memory paths work under the isolated local MCP, but the measured runs show no profitable result and the scenario needs point-in-time evidence, a broader universe, and denser reviews before it can meaningfully assess an investment approach.
