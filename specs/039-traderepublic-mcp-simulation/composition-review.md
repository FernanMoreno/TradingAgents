# Composition Review Report: Blind Trade Republic MCP Evaluation

**Date**: 2026-12-07
**Verdict**: PASS WITH RISKS

## Changed subsystems

- Scenario schema: optional Trade Republic identity metadata for scenario instruments.
- Evaluation adapter: local-only account, market-data, indicator, and order service with process-local locked state.
- MCP boundary: shared tool registration in tradingagents/traderepublic_mcp_tools.py; thin production wrapper in tradingagents/traderepublic_mcp_server.py; isolated scenario entry point in tradingagents/traderepublic_sim_mcp_server.py.
- Agent setup: traderepublic_operator uses Sonnet/medium and only the ten tools in trade_republic.
- Local client configuration: Claude user MCP and OpenCode global MCP route trade_republic to the blind scenario process. Existing live and explicit transparent servers retain separate names.
- Documentation and feature artifacts: blind/transparent behavior, setup, data provenance, risk, and static-quote limits.

## Neighbors reviewed

- Scenario loader/model and offline replay engine.
- Shared Trade Republic Pydantic response models and candle/indicator helper.
- Live Trade Republic service, broker, client, provider, session, execution runner, store, and approval path.
- Normal and scenario-backed MCP tool registration and stdio entry points.
- Existing live MCP contract tests and new simulation MCP tests.
- Claude agent profile and Claude/OpenCode MCP registration/health.

Source inspection confirmed the indicator helper consumes supplied candles and has no network client. The simulation entry point imports the shared registration module directly and does not import the live wrapper. The normal live wrapper retains lazy live service construction and rejects simulated/blind mode flags, even when a caller injects a service.

## Contracts and invariants checked

- All ten tool names, JSON input schemas, descriptions, and annotations match the live factory in blind mode.
- Blind descriptions and returned results omit simulation-specific markers; transparent mode labels local data.
- The isolated entry point always injects the local service. It has no import path to the live service, broker, client, provider, runner, execution store, HTTP clients, or yfinance.
- Preview does not mutate account state. Invalid and unaffordable requests do not change balances or orders.
- Account/order writes are protected by a reentrant lock. Concurrent buy requests cannot overspend cash.
- Process restart initializes state from the selected scenario.
- Historical quote time is retained. The agent has no tool for advancing or cancelling orders.
- Identical requests are not idempotent because the shared tool schema has no idempotency key. The agent instructions require reading orders and balances before retrying an ambiguous request.

## Architecture checks

- Import Linter: 4 contracts kept, 0 broken.
- Project composition check for tai: PASS.
- Ruff check for changed Python modules and tests: PASS.
- The named verification-before-completion and systematic-debugging skill files were not present in the installed skill directories; final checks and root-cause tracing were performed directly against source and executable gates.
- Graphify: unavailable. The configured interpreter path is missing and the existing graph snapshot predates this change. The untracked graphify-out directory was preserved; impact was reviewed directly against source.

## Composition and integration scenarios

- Listed and called all ten tools in transparent and blind modes through FastMCP.
- Compared input schemas with the live factory.
- Denied socket creation/connect in the scenario MCP integration test.
- Verified the simulation entry point does not instantiate TradeRepublicService.
- Exercised market fills, rejected/unaffordable orders, unmarketable limits, partial fills and reservations, post-order snapshots, restart reset, concurrent cash contention, wrong currency, bad/duplicate identity metadata, and repeated identical requests.
- OpenCode reports the neutral trade_republic server connected. Claude configuration is present and the agent profile validates; Claude's MCP health listing was skipped because the workspace is not trusted in that CLI context.

## Contract tests and regression results

- Focused live and scenario MCP contract suite: 16 passed.
- Full suite: 2387 passed, 2 skipped, 116 subtests passed. Skips were the unavailable Bedrock dependency and an unconfigured live DeepSeek API test.
- Import Linter and project composition checks passed.
- Agent profile validation passed.
- Private scenario validation passed for EUR 10,000 cash, SAP and ASML favorites, 258/260 daily rows, last timestamp 2026-12-07.

## Real dependencies used

FastMCP and the configured local OpenCode MCP client were exercised. No live broker, account, browser, external database, or network market-data provider was used by the MCP integration tests. Testcontainers is not applicable because the changed service has no external datastore or disposable service dependency. Pact is not applicable because the provider, wrapper, and consumers share one repository and the contract is checked against the common tool factory.

## Failures and root causes

The first Import Linter run found a transitive path from the simulation entry point through the live MCP module into the broker and execution stack. The live wrapper was split from the shared tool-registration module, and the blind entry point now imports only the shared module. The final architecture gate passes. Ruff also found a loop-variable closure in the live-service construction test; binding the server as an argument removed the issue. A later parity assertion caught a conditional that gave the blind request tool the transparent-mode description; the branch now serves the ordinary live description and focused/full suites pass.

The local model invocation was not run: the prior Claude CLI attempt returned no_credential. The profile and server configuration were validated independently.

## Residual risks

- The blind scenario uses public adjusted Yahoo Finance candles and a EUR 10,000 placeholder account because live account/favorites reads returned BrokerError. It is not the owner's actual balance or favorites.
- Quotes remain at the final historical candle and do not advance. This MCP setup can check a decision and local order transition; it cannot measure long-run strategy profitability or show that the agent will make money.
- Local fill assumptions omit venue queue position, taxes, market impact, currency conversion, and every corporate action. Partial orders remain open because the current tool set has no cancellation or time-advance operation.
- A repeated request can create another order. After an ambiguous response, the profile reads orders and account state before retrying, but the tool contract cannot guarantee idempotency.
- Claude MCP health was not checked because the CLI marked the workspace untrusted. OpenCode's neutral server connected successfully. No Claude model invocation occurred without credentials.

## Review conclusion

The normal MCP contract is available through the blind agent profile, while the implementation and configured alias route requests to an isolated local service. The architecture and regression checks pass. This completes the blind tool-workflow evaluation setup; it does not complete a profitability study.
