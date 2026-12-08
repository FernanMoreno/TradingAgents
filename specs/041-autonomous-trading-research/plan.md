# Implementation Plan: Research-Driven Trade Republic Trading Agent

**Branch**: `032-execution-integrity` | **Date**: 2026-12-08 | **Spec**: [spec.md](spec.md)

## Summary

Give the Trade Republic operator structured research tools for its holdings, favorites, and configured candidate searches. Add a point-in-time blind evaluation that invokes the operator through the same Trade Republic MCP contract, carries one portfolio across decisions, and settles orders on later candles. Keep data acquisition, decision time, portfolio state, and execution costs explicit and auditable.

FreeHand is not a data provider. Its upstream README describes an agent harness with one unrestricted shell tool and explicitly says it has no sandbox or approval prompt. It adds execution freedom while exposing the process's files, environment, credentials, and network. Do not connect it to the live Trade Republic session. A disposable VM/container with no live credentials could be considered for offline experiments, but it does not replace the research or simulation services. [Upstream README](https://github.com/microsoft/FreeHand#security)

## Technical Context

**Language/Version**: Python 3.11+<br>
**MCP boundary**: Existing live and simulation Trade Republic servers<br>
**Candidate providers found during inventory**: Yahoo Finance news/search and profiles, Alpha Vantage news/fundamentals, SEC EDGAR 8-K metadata and XBRL facts, Trade Republic candles and quotes
**Storage**: Scenario-local, timestamped prices/research and evaluator-owned portfolio state for blind replay; existing account session remains separate
**Testing**: Provider fixtures, MCP contract parity tests, point-in-time/no-lookahead tests, next-candle fill tests, evaluator replay and budget tests
**New API keys**: Not assumed. Provider availability and missing coverage must be explicit.

**Source-verified constraints**: Yahoo ticker news fetches only its latest bounded result set before filtering requested dates; SEC 8-K items are metadata, and SEC XBRL facts have filing dates; Alpha Vantage statement filtering currently uses fiscal period end rather than report publication date and is not safe for point-in-time replay. The live Trade Republic service exposes text search, not an exhaustive screener. The Trade Republic MCP simulator fixes its clock at the last scenario candle and fills a request immediately at that snapshot. The separate deterministic engine already fills pending orders on later candles, but `backtest.py` evaluates independent decisions and has no carried portfolio. Reuse must respect these boundaries.

## Constitution Check

The repository has no populated project constitution or Spec Kit setup/template scripts. The required user-provided `AGENTS.md` and `AI_WORKFLOW.md` govern this work. Existing files in feature 040 and unrelated work remain untouched; feature 041 is the active specification.

## Design

### Research path

- Normalize research output into dated records with instrument identity, provider/source, retrieval time, source observation time, publication time for news, requested date window, link, and coverage status.
- Discover from current holdings/favorites, user-configured instrument identifiers, and bounded Trade Republic text-search queries. Label results as a partial universe unless a data provider proves exhaustive coverage; do not claim a whole-market scan.
- Reuse existing provider functions after verifying their contracts. Add bounded query-news search for company, sector, or market terms. Prefer structured records; retain source, publication, retrieval, and coverage metadata.
- Keep broker quotes and identifiers authoritative for live execution. Research-vendor candles and current fundamentals are contextual inputs with clear provenance and adjustment/vintage labels.
- Treat article text as untrusted evidence. Return bounded items and summaries; do not make fetched content executable or permit it to alter tools or risk limits. The operator has no shell/browser tools, and all order requests still pass the deterministic execution gate.
- Current-only fundamentals may inform a live decision but must not be injected into a historical step unless a historical vintage exists at that timestamp.

### Agent path

- Before any proposal, collect portfolio context, fresh broker quote, appropriate candle history, company news, wider market/sector news, and available company/filing information.
- Produce bull and bear evidence, distinguish facts from inference, name coverage gaps and data ages, state an invalidation point and size rationale, and allow `hold` as a first-class decision.
- The agent receives only the tools configured for the current mode. Research tools grant no filesystem, shell, session-file, approval, or live-submit access.

### Blind evaluation path

- Add scenario-local research snapshots and an evaluator-owned clock. The evaluator advances the timestamp between decisions; no clock-advance control is exposed to the blind agent.
- At every decision, expose only candles and research items available by the timestamp. Start a fresh Claude Code `--print` invocation with the same operator instructions, only the blind Trade Republic MCP server, no built-in shell/browser/file tools, and no live MCP configuration.
- Carry cash, positions, average costs, pending orders, and fills in evaluator state. Requests made after a candle close are first eligible on a later candle. Reuse the deterministic engine's execution assumptions and preserve partial fills, maximum wait, and cash/position gates.
- Record decisions, tool calls, orders, fills, fees, spread/slippage, equity, drawdown, exposure, turnover, model/prompt versions, model-call cost, and input fingerprints. Compare with cash and a buy-and-hold basket baseline.
- Keep decision cadence, total model-call budget, and maximum steps configurable. A 100-step run validates orchestration and gives a sample; it is not evidence that the strategy will remain profitable.

### Live order authority

- Preserve existing account identity, freshness, risk, approval, kill-switch, and ambiguous-outcome recovery gates.
- This feature expands research and simulation. It does not grant a general shell or change live order approval/dispatch. Automatic live dispatch remains disabled until a separate account-level mandate is explicitly configured.

## Contracts and Boundaries

- **Research service**: Returns bounded, schema-validated records and explicit coverage gaps; provider errors are sanitized.
- **Instrument contract**: Research results attach to ISIN and exchange identity resolved through the Trade Republic instrument service.
- **Time contract**: Every item has a known retrieval or observation time. Historical evaluation only exposes items valid at the current decision timestamp.
- **Live/simulation contract**: Shared tool names and schemas; the simulator cannot import live broker or execution modules and has no credentials or network data fetch path.
- **Execution contract**: Research cannot dispatch orders. Live requests pass existing gates; simulated requests use the same risk checks and configured fill-cost model.
- **Configuration contract**: Provider settings are explicit; no secret values or session file paths are returned to tools or agent messages.

## Validation Strategy

1. Add provider tests for dated news, query search, current-only fundamentals, unavailable sources, duplicate/future/out-of-window articles, and source metadata.
2. Verify tool schema and descriptions match between live and blind servers, while simulation labels stay hidden only in blind mode.
3. Use a fixture with known decision-time cutoffs to prove no future candle, news item, or non-vintage fundamental reaches a decision.
4. Run a synthetic multi-step blind evaluation through the same MCP methods and assert the live broker is never constructed, tool schemas match, the agent has no shell/browser tools, and no same-candle fill is possible.
5. Run a Claude Sonnet medium pilot over a bounded scenario and call-cost budget; inspect the decision trace and net return against cash and buy-and-hold after costs. Do not interpret one scenario as a strategy validation.
6. Test a valid no-trade run, next-bar simulated fills, partial fills, risk-gate refusal, and restart/replay behavior.
7. Run focused tests, the full suite, Ruff, Import Linter, and project composition checks; inspect the final diff and source/host configuration.

## Risks

- News coverage, timestamps, summaries, and rate limits differ by provider; absent data must not be mistaken for no news.
- Yahoo/Alpha Vantage current fundamentals and adjusted historical prices can introduce look-ahead or adjustment-basis errors if mixed without explicit labels.
- The Trade Republic API is private and can change. Research vendors must not silently replace broker execution prices.
- One-year/two-instrument evaluations are too small to validate a durable edge. The report must show the sample and cost assumptions.
- Arbitrary web content may contain prompt injection. Research data must remain inert text with source links and bounded size.
- FreeHand's unrestricted shell is incompatible with a process that can read the live session file. It is not part of the live agent path.

## Project Structure (proposed; verify against current source before implementation)

```text
tradingagents/dataflows/                    provider adapters and date filtering
tradingagents/execution/broker/traderepublic/ instrument and live quote identity
tradingagents/traderepublic_mcp_tools.py     shared research tool schemas
tradingagents/traderepublic_mcp_server.py    live research adapter wiring
tradingagents/traderepublic_sim_mcp_server.py blind research adapter wiring
tradingagents/simulated_traderepublic_service.py local state and risk/fill behavior
tradingagents/evaluation/                    chronological blind evaluation runner
tests/                                        provider, contract, time and replay tests
```

**Structure Decision**: Keep external-data fetching in the existing dataflow layer, instrument mapping at the Trade Republic service boundary, shared tool schemas in the MCP tool factory, and replay time/state in the simulation layer. A new evaluator may orchestrate these pieces but must not import or call the live broker.
