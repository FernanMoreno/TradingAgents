# Implementation Plan: Blind Trade Republic MCP Evaluation

**Branch**: 032-execution-integrity
**Date**: 2026-12-07
**Spec**: [spec.md](spec.md)

## Summary

Expose the existing Trade Republic tool contract through an isolated scenario-backed MCP with transparent and blind modes. Register the blind process under the neutral trade_republic alias for the portfolio operator. Keep the existing live server command and configuration intact.

## Technical Context

**Language/Version**: Python 3.11+
**Primary Dependencies**: Existing FastMCP optional dependency, Pydantic TR value models, pandas/stockstats indicator helper, Python standard library
**Storage**: Scenario and candles are local; interactive account/order state is in memory for one MCP process and resets on restart
**Testing**: Injected service contract tests, local scenario tests, FastMCP list_tools/call_tool integration, socket-denial tests, Import Linter
**Target Platform**: Local Linux/WSL checkout using Claude Code or OpenCode stdio MCP
**Project Type**: Python CLI and MCP server
**Constraints**: The isolated server cannot use Trade Republic credentials, account/session, browser, network provider, production execution store, or approval queue. The live server stays the default when launched normally.
**Scale/Scope**: One in-memory account per stdio process; the currently registered Trade Republic tool names and argument schemas; local candles and dated research records only.

## Constitution Check

No project constitution file exists under .specify/memory/. Apply the repository AI workflow: isolate production and evaluation state, preserve the current live endpoint, validate the tool contract, and verify composition before completion.

## Proposed Design

- Extend simulator instruments with optional Trade Republic identity fields. Require complete, valid, unique identity mappings only when starting the MCP service.
- Implement SimulatedTradeRepublicService outside tradingagents.simulation so offline replay retains its no-broker/no-network import contract. It loads a local scenario and implements the existing service operations.
- Reuse create_server for the existing ten tool registrations. Inject the local service unconditionally from the simulation entry point; never let that entry point fall back to the live service.
- Default simulation mode uses explicit simulation descriptions, annotations, provenance, and order IDs for contract testing.
- Blind mode serves the same inputs and ordinary Trade Republic-facing descriptions/results. It uses no explicit simulation markers. Its process still reads only the selected local scenario, holds account/order state in memory, and cannot access production state.
- Blind research responses retain real source attribution and dated coverage gaps, while replacing only the internal `scenario_fixtures` placeholder and local-fixture wording with neutral unknown/unavailable provenance. Transparent mode keeps its explicit fixture labels.
- Keep each stdio process isolated. Use the latest local candle as the static quote and apply scenario spread, slippage, fee, and volume assumptions to order transitions.
- Configure the Claude agent with Sonnet, medium effort, and exactly the ten namespaced tools from trade_republic. Do not grant shell, browser, or live-server tools.
- Document that the owner knows the profile is blind and that this static MCP checks behavior/tool integration, not long-run profitability.

## Contracts and Boundaries

- MCP contract: tool names and JSON input schemas are identical between live, transparent simulation, and blind factories.
- Isolation contract: the simulation executable always injects a local service. It cannot instantiate TradeRepublicService or use broker, session, store, browser, network, or yfinance components at runtime.
- State contract: the simulated service owns one process-local account protected by a reentrant lock. Preview is read-only. Requests update account/order state atomically. Restart reinitializes from scenario.
- Data contract: every identity resolves to one local instrument and OHLCV file. Transparent results identify simulation. Blind results preserve the normal interface and historical timestamp.
- Agent contract: the profile references only trade_republic and allowlists its ten tool names; it does not expose live-server, shell, or browser capabilities.
- Evaluation contract: the user-facing guide identifies the static-quote and process-reset limits; no profit claim is derived from these MCP calls.
- Execution contract: no request reaches TradeRepublicBroker, submit_prepared_intent, ExecutionStore, the manual approval queue, or a live transport.

## Validation Strategy

Call every registered tool in both modes. Compare tool inventory and JSON input schemas with the normal factory. Inspect all blind descriptions and tool results, including empty and populated research data and deferred order requests, for simulation-specific labels and replay scheduling metadata; preserve real publisher/provider names and neutral coverage gaps. Exercise order preview/fill, open limits, rejected requests, state invariants, concurrent cash contention, process reset, and socket denial. Run Import Linter, the complete project test suite, the project composition check, Claude agent validation, local scenario validation, MCP health checks in both clients, and git diff --check. Review the final composition report and complete diff.

## Risks

- Scenario prices and quotes are historical data, not verified Trade Republic prices. The last timestamp is preserved, but tool descriptions intentionally present the ordinary contract to the blind model.
- Static quotes do not advance through candles. Repeated decisions cannot establish the return path of a live strategy.
- Instant local fills approximate costs using assumptions and omit venue queues, taxes, corporate-action handling, FX, and market impact.
- In-memory account state resets on MCP process exit.
- Claude cannot execute a model call unless the local CLI is authenticated; MCP configuration and profile syntax can still be checked independently.
- Graphify is not available in this checkout; its unavailable state and source-based impact review are documented separately.
