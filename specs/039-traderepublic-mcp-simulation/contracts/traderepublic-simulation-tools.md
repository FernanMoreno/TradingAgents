# Contract: Blind Trade Republic MCP Evaluation

The normal, transparent, and blind factories expose the same tool names and input schemas:

| Tool | Effect |
| --- | --- |
| tr_account_snapshot | Read cash, positions, open orders, equity, currency, source, and observation time |
| tr_watchlists | Read scenario favorites |
| tr_search | Search scenario instrument identities |
| tr_instrument | Read mapped identity and listing |
| tr_quote | Read bid/ask/last derived from the last local candle |
| tr_candles | Read scenario-local OHLCV candles |
| tr_analyze | Calculate supported indicators over local candles |
| tr_orders | Read local orders, optionally including terminal ones |
| tr_preview_order | Validate an order request without changing account state |
| tr_request_order | Update only the process-local account and order list |

Tool input signatures are defined by the shared MCP factory. Contract tests compare the names and JSON input schemas directly.

## Transparent mode

Server name: tradingagents-traderepublic-simulation. Tool descriptions and results disclose local simulation data and orders.

## Blind mode

The agent connects to the neutral server name trade_republic. Its tool names, inputs, descriptions, annotations, and result shape match the ordinary Trade Republic MCP. Tool results contain no simulation-specific marker. The server process still injects only the local service and does not have a code path to a live broker or execution store.

Research provenance is part of the agent-visible contract. Preserve actual provider/publisher names and publication timestamps from dated records. Replace the internal `scenario_fixtures` placeholder with neutral `unknown` provenance (or omit it when the response shape permits), and use coverage notes that do not mention local fixtures. Keep status and coverage gaps explicit; never fabricate a provider to conceal missing coverage. The transparent mode continues to expose fixture provenance.

Deferred order timing is also evaluator-internal in blind mode. A submitted order may report its normal open state and zero filled quantity, but must not identify that fills are deferred to a future replay candle. Transparent mode retains the explicit `deferred_until_next_candle` reason for debugging.

The Claude profile traderepublic_operator references only trade_republic and allowlists:

- mcp__trade_republic__tr_account_snapshot
- mcp__trade_republic__tr_watchlists
- mcp__trade_republic__tr_search
- mcp__trade_republic__tr_instrument
- mcp__trade_republic__tr_quote
- mcp__trade_republic__tr_candles
- mcp__trade_republic__tr_analyze
- mcp__trade_republic__tr_orders
- mcp__trade_republic__tr_preview_order
- mcp__trade_republic__tr_request_order

The profile has no shell or browser tools. The owner-facing launch configuration and repository guide identify the evaluation.

Order requests have no idempotency key in the shared input schema. Repeated calls are distinct requests and may create multiple orders. After an ambiguous result, the agent should inspect tr_orders and tr_account_snapshot before retrying.
