# Implementation Plan: Research-Driven Trade Republic Trading Agent

**Branch**: `032-execution-integrity` | **Date**: 2026-12-08 | **Spec**: [spec.md](spec.md)

**Input**: Active specification in `specs/041-autonomous-trading-research/spec.md`.

## Summary

Complete the Trade Republic agent as one auditable capability: configured research providers return dated, identity-resolved evidence; the agent receives current portfolio and mandate facts plus bounded structured decision history; blind evaluation reuses the same tool contract with point-in-time local data; and live order actions remain behind the existing hard gates, with manual approval as the default. Add scenario-matrix evaluation and make annualized risk metrics follow the price-series interval. No result or requirement promises future profit.

## Technical Context

**Language/Version**: Python 3.11+<br>
**Primary Dependencies**: Existing Pydantic models, Trade Republic client/provider, Yahoo Finance and Alpha Vantage adapters, SEC EDGAR adapter, shared MCP server/CLI services, and the current Claude Code evaluation runner<br>
**Storage**: Scenario files and hashed provenance sidecars; evaluator-local decision records and order/fill journals; existing SQLite execution store for live requests and approvals<br>
**Testing**: Pytest, Ruff, Import Linter, live/blind tool-contract tests, simulation replay tests, and `project-composition-check tai`<br>
**Target Platform**: Local Linux/WSL and supported developer hosts; live broker session remains outside the blind evaluator<br>
**Project Type**: Python library, CLI, and MCP servers<br>
**Performance Goals**: Produce bounded research/context results; complete configured chronological runs within their step/date/timeout limits and any enabled model-cost budget; report unknown provider cost honestly; do not make a release-quality claim from one pilot<br>
**Constraints**: No network research, shell, browser, credentials, or evaluator clock in the blind agent process. Unknown price basis or unsupported interval must be reported. Live automatic execution must fail closed unless every explicit account authorization and risk gate passes.<br>
**Scale/Scope**: One account per live context; a configured candidate universe; repeated decisions over local historical scenarios; minimum release-readiness matrix of three runs with a holdout window.

## Constitution Check

- No populated `.specify/memory/constitution.md` exists. The repository instructions in the parent `AGENTS.md` and `AI_WORKFLOW.md` govern the work.
- The active feature is `041-autonomous-trading-research`, selected by `.specify/feature.json`.
- The checkout does not contain Spec Kit setup scripts or `.specify/extensions.yml`; the active feature pointer and existing design artifacts are used directly.
- Existing approval, identity, freshness, risk, protection, kill-switch, and unknown-outcome gates remain authoritative. No unrestricted shell or browser access is added to the trading agent.

## Approaches

1. **Give the agent general browser and shell access.** Rejected: it would make provider coverage and point-in-time behavior difficult to audit and expose the process to credentials and untrusted page content.
2. **Append prior model responses to each prompt and improve only the backtest report.** Rejected: context grows with run length, free-form responses are not current account truth, and a narrow replay still cannot support broad performance claims.
3. **Use a shared, bounded research and decision-context contract, isolated evaluator state, repeatable scenario matrices, and explicit live policy gates.** Selected: it builds on existing provider adapters, shared live/blind MCP schemas, order checks, and evaluator-owned time while keeping research, portfolio state, and dispatch auditable.

## Design

### Research path

- Normalize provider results into records with stable instrument identity, provider/source, retrieval time, source observation time, publication time for news, requested window, vintage, link, and coverage status.
- Allow configured providers and local historical datasets behind one response contract. Preserve provider disagreement and unsupported coverage; do not silently substitute one listing, currency, or source for another.
- Resolve candidates from holdings, favorites, and bounded configured text searches. Mark the returned universe as partial unless the source proves exhaustive coverage.
- Return a bounded candidate research brief combining identity, price history, supported indicators, news, company/filing context, provenance, and gaps. Current-only facts can inform live decisions but are excluded from historical replay.
- Treat fetched content as inert, untrusted evidence. The agent gets typed research operations only; provider results cannot change tool access or the configured risk mandate.

### Decision context and memory

- Build each decision context from the latest broker account/order snapshot, the active risk mandate, the requested candidate brief, and a bounded set of relevant prior decision records.
- Store a structured record with decision time, candidate identities, action, concise thesis, evidence references, invalidation conditions, order references/statuses, outcome when known, and source/as-of metadata. Bound thesis summaries to 4,000 characters and invalidation conditions to 300 characters; expose both limits to the agent and require only declared fields. Order tools require positive integer instrument units. Do not feed prior raw assistant responses or article bodies back as memory.
- Keep full prompt/response artifacts only in the evaluator's private run output and audit metadata. The agent-facing history contains selected structured records within a server/evaluator-owned `DecisionContextPolicy` that caps serialized size and record count; the agent cannot raise those limits. Stale or conflicting records are marked and never override the broker snapshot.
- Keep live and scenario journals separate. In a blind run, a record or outcome becomes visible only after its evaluator timestamp; the agent receives no explicit simulation label.

### Blind evaluation and scenario matrix

- The evaluator owns time, state, settlement, and budgets. The agent gets the same tool names/input schemas as the live operator, backed only by local scenario data and simulated account state.
- The shared `tr_search` input schema enumerates the filters actually accepted by the live adapter; its description explains that ETF search uses the `fund` filter.
- Keep cash, positions, average costs, open orders, fills, and structured decision records across chronological steps. New orders cannot fill on the candle that created them. Cancellation takes effect only after its request is processed at an eligible later boundary.
- Preserve interval and price-adjustment metadata from data sidecars. Compute annualized volatility and Sharpe only when all price series use one supported convention and the sample is adequate; derive periods/year from the declared interval and cadence. If metadata is absent, intervals conflict, or a sample is insufficient, mark annualized values unavailable with a reason.
- Add a matrix manifest referencing separately prepared scenario files, with per-run date window, universe, holdout/development role, and shared model/budget settings. Run each scenario independently, then write a comparison report with each benchmark, market conditions, model cost, data fingerprint, price basis, and modeled/unmodeled costs.
- Require a release-readiness matrix to include at least three configured runs and one holdout window. A matrix report describes the sampled periods and does not forecast future performance.

### Live order authority and order lifecycle

- Manual approval stays the default. Research and decision-context tools remain read-only; the operator cannot alter its policy or risk limits.
- Permit automatic live dispatch only when all of the following hold: execution configuration allows live; the existing live confirmation phrase is present; configured go-live evaluation and protection requirements pass; the account-level approval policy explicitly enables automatic live mode; and the normal final identity, quote-freshness, portfolio, exposure, loss, order-count, and kill-switch gates pass. Missing, invalid, or stale authorization fails closed.
- Use one policy store for MCP and CLI order requests. Do not hard-code manual policy inside the MCP service, and do not let an MCP input enable automatic mode.
- Add an auditable cancellation-request path for open simple orders. A live MCP request always waits for explicit owner approval through the CLI, even when live order auto-dispatch is enabled. Re-read the same account, broker status, and identity before dispatch and reconcile by broker order ID after timeouts. Never blindly retry.
- A replacement is a sequence: request cancellation, confirm terminal cancellation, refresh quote/risk, then create a new order intent. If cancellation remains pending or ambiguous, do not submit the replacement.

## Contracts and Boundaries

- **Research**: Shared live/blind response shapes carry instrument identity, bounded data, source/as-of metadata, and coverage gaps. Provider failure is sanitized.
- **Decision context**: A bounded, timestamped context is built from current account truth, risk policy, candidate evidence, and selected structured records. Raw conversation history is not used as memory.
- **Scenario matrix**: A manifest references immutable local scenarios; every row has its own output, state, data fingerprint, and holdout/development designation. The matrix aggregator has no broker or data-fetch path.
- **Live/blind parity**: Blind tools keep the same names and schemas, but cannot access live credentials, live broker modules, network-backed providers, shell/browser, or the evaluator clock.
- **Orders**: Preview/request/status/cancel actions use exact ISIN/order identity. Manual approval is default; live auto policy is account-level and cannot be changed by the agent. Cancellation/replacement recovery is status-first and non-retrying.
- **Agent compatibility**: Risk, evidence, approval, decision-memory, and order contracts live in shared CLI/MCP services. MCP names and input schemas are shared; live and blind order descriptions/annotations match to preserve blindness, while transparent simulation identifies local-only effects. Claude is the current chronological evaluation runner, not the owner of those capabilities or their memory.
- **Data limits**: Reports retain currency, interval, adjustment basis, source coverage, and whether dividends/corporate actions, FX, taxes, spread, slippage, liquidity, and market impact were modeled.

## Validation Strategy

1. Add failing tests first for decision-record schema, policy-configured bounded selection, stale/conflicting context, provenance, and mode separation.
2. Verify a research brief resolves exact ISIN/listing and preserves source, timestamp, currency, vintage, and missing-coverage behavior in both live and blind tools.
3. Test interval-metric conventions with daily, intraday, weekly, monthly, mixed-interval, missing-metadata, and insufficient-sample fixtures.
4. Test matrix validation, holdout labeling, per-run isolation, aggregate budgets, reproducible fingerprints, and partial-run failure reporting.
5. Test live dispatch authorization as a deny-by-default truth table covering missing phrase, failed go-live criteria, missing protection, policy defaults, automatic opt-in, hard limits, stale quotes, identity mismatch, and kill switch.
6. Test cancellation with status changes, partial fills, fill/cancel races, transport timeouts, duplicate order IDs, and replacement blocked until cancellation confirmation.
7. Re-run the blind/live schema parity and no-lookahead composition scenarios; verify blind processes cannot load live modules, credentials, or external research providers.
8. Run applicable focused and project tests, Ruff, Import Linter, and `project-composition-check tai`; review the final diff and generated Graphify impact.

## Risks

- Provider coverage, historical availability, publication timestamps, and adjustment bases differ. Unknown or conflicting data must remain explicit.
- Context records can create anchoring or preserve an invalid thesis. Current account state and thesis invalidations must take precedence, and the agent must remain free to hold or reverse.
- Interval metadata may be missing in hand-authored scenarios; annualized metrics then remain unavailable rather than assuming daily data.
- Different currencies and corporate-action assumptions can make benchmarks incomparable; the matrix report must identify incompatible runs.
- Live authorization is high impact. The MCP path currently bypasses the CLI's live preflight by hard-coding live-enabled execution and manual approval; shared preflight and fail-closed tests are required before enabling any automatic mode.
- Cancellation is not atomic with replacement. An uncertain cancel must stop the replacement sequence until the broker confirms terminal state.
- The existing pilots are narrow and unprofitable versus their passive benchmarks. More runs improve evaluation coverage but do not establish an enduring edge.

## Project Structure

```text
tradingagents/research/                         normalized research contracts and adapters
tradingagents/dataflows/                        source-specific historical/news/company data
tradingagents/execution/broker/traderepublic/   live instrument, quote, order, and policy boundary
tradingagents/execution/approval.py             shared approval policy
tradingagents/traderepublic_mcp_tools.py         shared live/blind tool schemas
tradingagents/simulation/scenario.py             local data, interval, and research provenance
tradingagents/evaluation/                       decision context, metrics, and chronological runner
cli/simulation_commands.py                       single-run and matrix evaluation commands
tests/                                           provider, context, contract, policy, and replay checks
specs/041-autonomous-trading-research/            plan, data model, contracts, quickstart, and tasks
```

**Structure Decision**: Keep provider fetching out of replay, instrument identity at the Trade Republic boundary, shared tool schemas in the MCP tool factory, evaluator-owned state/time in the simulation layer, and live authorization in the execution policy boundary. The matrix command orchestrates isolated evaluator runs and cannot reach a broker.
