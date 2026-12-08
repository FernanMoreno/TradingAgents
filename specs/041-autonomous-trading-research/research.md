# Research: Research-Driven Trade Republic Trading Agent

## Decisions

### FreeHand role

**Decision**: Do not add FreeHand to the live trading path. Keep it as an optional future harness for isolated offline experiments only.

**Evidence**: The Microsoft FreeHand README describes a shell-first agent harness. Its security section says it has no sandbox or approval prompt and that commands run with the user's permissions, files, network, credentials, and environment. That grants flexibility but does not provide news, market history, broker abstractions, or portfolio controls. [FreeHand README](https://github.com/microsoft/FreeHand#security)

**Rationale**: The current task needs dated research sources and a repeatable simulation clock. Those belong in typed MCP/dataflow services. A shell-capable model in the same OS identity as the live session could read or misuse the session file, bypass structured tool gates, and execute commands based on untrusted article text. A sandboxed VM with synthetic data could be evaluated later, without mounting the live home directory or session file.

### Agent objective and no-trade decisions

**Decision**: Optimize net risk-adjusted results under an explicit mandate; never optimize for trade count or promise income.

**Rationale**: The previous blind Sonnet trial read the synthetic account, favorites, prices, candles, and indicators. It held cash because the technical setups conflicted and the most recent bars were low-volume and about a day old. A separate simulation preview for 12 SAP shares passed the configured risk gate, so the no-trade outcome was the agent's selection, not an execution rejection. This validates the need for news/research context and better evaluation; it does not prove that the no-trade decision was optimal.

### Research coverage

**Decision**: Add bounded per-instrument news, query-based company/sector/market news, company information/fundamentals, and historical price research. Preserve current Trade Republic candle and quote tools.

**Rationale**: Repository inventory found provider modules for Alpha Vantage and Yahoo Finance news/fundamentals and SEC/EDGAR data, plus a separate Trade Republic candle path. Reuse these after verifying exact output, point-in-time behavior, cache semantics, and failure handling. Do not assume any provider supplies complete or real-time coverage.

### Point-in-time integrity

**Decision**: Historical decisions may consume only records available by their simulated decision timestamp. Current-only fundamentals must be marked and excluded from historical replay.

**Rationale**: Current company snapshots can contain values that were not publicly known at an earlier backtest time. Article publication dates and bar timestamps need the same cutoff. If vintage is unavailable, the evaluator must omit the field rather than leak it.

### Execution boundary

**Decision**: Keep research read-only. Keep live order authority behind the existing configured account gates; use the blind simulator for autonomous order experiments.

**Rationale**: The user has requested agent order capability, but a general-purpose shell harness is not needed to achieve that. Simulation should exercise the same trading tools without exposing a live session. Any automatic live dispatch needs an account-specific risk mandate, explicit capital/loss limits, and a separate review of the order path.

## Source inventory to verify against implementation

- Yahoo Finance price-history and news modules.
- Alpha Vantage news and company-fundamentals modules.
- SEC/EDGAR company filing data.
- Trade Republic candles, live quote, instrument identity, and existing `tr_analyze` tool.
- Blind simulation service, current scenario schema, order gate, and fixed-candle fill model.
- Existing analyst and research skills in `.agents/skills/` and `.claude/agents/`.

## Alternatives considered

- **FreeHand for live execution**: Rejected because its shell is unrestricted and it has no approval/sandbox layer; it does not add a data feed.
- **Only add a news API**: Rejected because the previous no-trade trial also lacked company context and a multi-step evaluation; one extra source would not answer whether the agent can generate net returns.
- **Force the agent to trade**: Rejected because a trade-count objective would reward unnecessary risk and would hide valid no-trade cases.
- **Treat current fundamentals as historical**: Rejected because it introduces look-ahead bias.

### Structured decision context

**Decision**: Store bounded decision records separately from full evaluator prompts and model responses. Each record carries the decision timestamp, resolved instruments, action, concise thesis, evidence references, invalidation conditions, order references/status, outcome when it becomes known, and source/as-of metadata. Build later context from current broker truth, the active risk mandate, current candidate evidence, and a bounded relevant subset of those records.

**Evidence**: The evaluator currently appends every earlier model response to each subsequent prompt, truncating each response to a maximum length but not bounding the number of records. The simulation trace already stores timestamps, tool calls, orders, and model outputs, while live account and order state are available from the broker service. These are distinct sources of truth and must not be collapsed into free-form chat memory.

**Rationale**: A fixed-size context prevents prompt growth from scaling with total run length and makes it possible to trace which old thesis influenced a new decision. The broker remains authoritative for positions, cash, and order status. Full responses remain available for post-run audit but are not returned as the memory context.

### Frequency-aware evaluation metrics

**Decision**: Read the interval convention from validated price-data provenance. Calculate annualized risk metrics only when all price series use one supported convention and the sample is adequate; expose the periods-per-year convention in each report. Mixed intervals, absent metadata, or insufficient observations produce an explicit unavailable reason.

**Evidence**: `sim fetch` supports minute through quarterly bars and writes the source interval and adjustment basis to a hash-checked metadata sidecar. The agent evaluator currently multiplies variance by 252 for every run, even though its portfolio marks follow the scenario candle timestamps.

**Rationale**: Reusing the verified sidecar avoids inferring daily data from dates or inventing a trading calendar. A report that withholds an unsupported statistic is more useful than a precise-looking but mis-scaled number.

### Scenario matrix

**Decision**: Use an explicit matrix manifest that references immutable scenario files, labels each run as development or holdout, supplies a total model-cost ceiling, and keeps each run's state/output separate. The aggregator reports comparisons and coverage; it never exposes another run's data to an agent.

**Rationale**: Reproducible, separately fingerprinted runs allow the owner to vary dates, candidate universes, and portfolio starts without changing the agent contract. A holdout window reduces the risk of treating repeated tuning on the same dates as independent evidence.

### Shared live order authorization and cancellation

**Decision**: Keep manual approval as default. A Trade Republic MCP order request may dispatch automatically only if execution configuration allows live; the existing explicit live confirmation phrase is present; configured go-live evaluation and protection requirements pass; the account approval policy explicitly enables automatic live mode; and all final identity, quote-freshness, portfolio, exposure, loss, order-count, and kill-switch gates pass. MCP inputs cannot enable this policy. Live cancellation requests always wait for owner approval in the CLI, even when automatic order entry is enabled. Recheck account scope, broker order status, and exact order identity before the single dispatch. Reconcile by order ID after an ambiguous response; replacement waits for cancellation or another terminal order state before a fresh gated request.

**Evidence**: The shared CLI and MCP service now use one fail-closed live authorization helper and account-level `allow_live_auto` policy. Live order auto-dispatch still re-enters the ordinary final risk and identity checks. The shared `tr_request_cancel_order` only stages a request; CLI owner approval dispatches once, and status refresh never resends. Blind cancellation mutates only the local simulated order book.

**Rationale**: MCP and CLI share execution authority so model choice cannot change risk policy or order semantics. Explicit default-off authorization preserves the user's desired automatic capability without allowing research or agent instructions to toggle real-money authority. Cancellation is not atomic with replacement, so uncertain broker state must stop the sequence.

### Source and price-basis reporting

**Decision**: Preserve each provider's reported history basis and explicitly report whether dividends/corporate actions, currency conversion, taxes, spread, slippage, liquidity, and market impact are modeled. Matrix comparisons mark runs with incompatible currency or price basis as non-comparable instead of silently adjusting them.

**Rationale**: Historical Yahoo prices are auto-adjusted; scenario files can also be supplied without a provenance sidecar. Neither case by itself establishes Trade Republic execution prices or a complete total-return series.
