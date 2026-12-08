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
