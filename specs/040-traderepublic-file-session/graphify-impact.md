# Graphify Impact: Use Private Trade Republic Session in MCP

## Graphify status

Graphify could not provide a current impact graph in this checkout. There is no `graphify` executable or Graphify MCP tool available in the session. The checked-in workspace artifact `graphify-out/graph.json` is dated 2026-10-08 and its query contains the old Alpaca broker symbols but none of the current Trade Republic session, broker, or MCP symbols. It is stale for this change and was not treated as source evidence.

## Source-verified impact surface

The current source call path is:

```text
tradingagents.traderepublic_mcp_server.create_server
  -> TradeRepublicService
  -> TradeRepublicBroker
  -> TradeRepublicBroker._default_client
  -> TradeRepublicSession
  -> SessionStore.load / authenticated HTTP and websocket client
```

`TradeRepublicSession.__init__` currently normalizes the phone before it loads the session store. `TradeRepublicBroker._default_client` checks the phone before it selects a store. These two preconditions stop the MCP before the valid file-backed session can be read.

`FileSessionStore` uses one configured path and ignores its account-key argument. `TradeRepublicSession` uses the phone for that store key and the login request; authenticated reads use restored cookies and the persisted device identifier. Keyring storage still needs the phone as its account key.

Global live MCP entries exist independently in Codex, Claude, and OpenCode. They select the same private file session; no phone is stored in client configuration. Claude's MCP status showed the configured servers connected, including the isolated `trade_republic` blind scenario server. OpenCode's Trade Republic MCP entries use the legacy protocol handshake after the host's task-cancellation schema error; `opencode mcp list` currently reports the live and simulation servers connected. Codex's live entry is enabled and now sets the workspace `PYTHONPATH`, but the tool transport already attached to the current Codex session returns `Transport closed`. A fresh stdio client using that exact configured command and environment succeeds for account and favorites reads, so a Codex host reload is needed to refresh the stale connection. A separate local blind preview passed the simulation risk gate without creating an order; the Sonnet no-trade result was its strategy decision, not a broker rejection.

## Planned impact

- Change only Trade Republic session construction and broker default-client selection for explicit file storage.
- Preserve CLI login phone validation, keyring lookup, file permission checks, cookie handling, and fail-closed missing-session behavior.
- Add unit tests around the session/store and broker boundary.
- Add file-store kind/path only to the three global live MCP entries.
- Leave all simulation MCP entries, scenario files, and blind agent settings unchanged.
- Normalize the current private broker response boundary in `TradeRepublicProvider`: cash/available-cash rows, category-grouped portfolio rows, and flattened dotted watchlist instrument fields.
- Keep unsupported position valuation incomplete; `TradeRepublicBroker.snapshot()` already passes incomplete equity/position values into existing fail-closed execution gates.
- The shared `tradingagents/traderepublic_mcp_tools.py` dispatcher crosses to both `TradeRepublicService` (whose broker uses `asyncio.run`) and `SimulatedTradeRepublicService` (whose mutations are guarded by `RLock`). Dispatch synchronous methods via a worker thread; recheck simulated concurrency tests.
- `TradeRepublicSession.__init__` restores cookie state and freshness metadata used by `ensure_fresh()`. A newly constructed session must not mark restored cookies fresh without a remote refresh; verify HTTP and websocket first-use ordering and file persistence.

## Verification

The source facts above were rechecked against `tradingagents/execution/broker/traderepublic/client.py`, `tradingagents/execution/broker/traderepublic/provider.py`, `tradingagents/execution/broker/traderepublic/broker.py`, `tradingagents/execution/broker/traderepublic/service.py`, `tradingagents/traderepublic_mcp_tools.py`, `tradingagents/simulated_traderepublic_service.py`, `tradingagents/traderepublic_mcp_server.py`, `tradingagents/traderepublic_sim_mcp_server.py`, and the three live client configuration files. API-shape findings were checked against sanitized current responses and cross-checked against current unofficial Trade Republic clients; those private API schemas can change.
