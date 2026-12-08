# Research: Use Private Trade Republic Session in MCP

## Decision 1: Let file-backed MCP reads omit the phone

**Decision**: The live adapter may construct a session without a phone only when an explicit `FileSessionStore` is selected. The CLI login flow still requires the phone.

**Rationale**: The WSL environment has no usable OS keyring, so the owner completed CLI login into a private file. The MCP client configuration currently has no phone. File storage is one configured file and does not use the phone to select its content. A phone is still required in the login request and remains the lookup key for OS keyring storage.

**Alternatives considered**:

- Put the phone in three global MCP configurations: rejected because the user asked not to share it and this would persist personal data in plain client settings.
- Add a separate plaintext phone environment file: rejected because the existing file session makes it unnecessary for authenticated reads.
- Read browser cookies or use a browser-backed broker: rejected because the existing authenticated CLI session is the narrower supported local path.

## Decision 2: Reuse the same private session path in the live clients

**Decision**: Set the live MCP entries in Codex, Claude, and OpenCode to select file storage and the already-created WSL session file. Do not modify the simulation aliases.

**Rationale**: The user previously requested access from all three clients. They share the same WSL home, and the session file is already mode `0600`.

**Alternatives considered**:

- Change only the current Codex server: rejected because it leaves the other requested global clients with the same failure.
- Share live settings with simulation entries: rejected because the simulation must stay isolated from the live session.

## Evidence to verify against source before implementation

- Verified: `FileSessionStore.load/save/delete` ignores its account argument and uses the one configured file path.
- Verified: authenticated requests use restored cookies and the persisted device identifier; the login request body uses the phone.
- Verified: `TradeRepublicBroker._default_client` rejects missing phone before selecting the store, and `TradeRepublicSession.__init__` normalizes the phone before loading it.
- Verified: the saved session file exists with mode `0600` and contains an authentication cookie; cookie values were not printed.
- Verified at the start of the investigation: the live Codex, Claude, and OpenCode MCP entries had no session-store environment settings; simulation entries were separate. All three live entries now select the private file store. OpenCode's server process also needed a restart to reload the revised tool code.
- TDD decision: add session and broker regression tests first, confirm they fail against current behavior, then implement the narrow file-store path.
- Knowledge decision: no Obsidian note is needed; the durable boundary and security decisions are recorded in the source-facing spec and contract.

## Decision 3: Normalize current private API payloads conservatively

**Decision**: Add explicit support for list-shaped `cash` and `availableCash` responses, category-grouped `compactPortfolioByType` positions, and flattened dotted watchlist fields. Match cash by currency and account number when present; reject ambiguous mappings. Do not turn cost basis into market value. When a position has no supported current valuation, preserve it as incomplete so the existing execution risk gate blocks live action.

**Observed evidence**: A sanitized inspection of the current responses showed `cash` and payout-availability rows as lists with `accountNumber`, `amount`, and `currencyId`; `compactPortfolioByType` returns a `categories` list; watchlist items contain flattened keys such as `core.tickerSymbol` and `core.shortName`. The current provider expects cash dictionaries, flat position arrays, and nested `core` objects, so the first incorrect boundary is the response normalization adapter. After normalization, the refreshed file session succeeds through a new local MCP server. The MCP tools already attached to this chat still return sanitized `BrokerError` after host-restart attempts.

**External cross-check**: Current unofficial implementations also name `availableCash` as the trading-available cash topic, and describe `compactPortfolioByType` as categories containing positions with `netSize` and `averageBuyIn`. These sources are evidence for fixtures, not a stable broker contract: [handelsrepublik README](https://github.com/openinstruments-xyz/handelsrepublik), [Trade Republic client API comparison](https://github.com/visusnet/trade-republic-mcp-server/blob/main/docs/api-comparison-traderepublicapi.md), and [Quaestor Trade Republic adapter](https://github.com/felixschndr/quaestor/blob/main/source/backend/bank_handlers/trade_republic.py).

**Alternatives considered**:

- Sum every currency row: rejected because the account model and live order gates do not perform FX conversion.
- Reuse total cash as available cash: rejected because open-order reservations can make them differ.
- Treat average buy-in as current value: rejected because it is cost basis and can misstate exposure.

**Debugging procedure**: The `systematic-debugging` skill is not installed in the available skill roots. Reproduced the provider-boundary failure from the sanitized live-shape inspection, traced the first type mismatch to `TradeRepublicProvider.account_snapshot()` and `_instrument()`, and recorded the TDD fixtures before changing implementation.

## Decision 4: Dispatch synchronous service work outside the MCP event loop

**Decision**: The shared MCP tool wrappers run synchronous service functions using `asyncio.to_thread`. Keep each service's error sanitizer and the simulator's existing `RLock`.

**Root cause evidence**: A live provider read in a normal synchronous caller succeeds. The same service call through `FastMCP.call_tool()` fails with `traderepublic_operation_failed:BrokerError`; source tracing shows `TradeRepublicBroker._run()` calls `asyncio.run()` and explicitly rejects execution inside an active loop. FastMCP invokes the synchronous registered function from its async tool runner, so the first incorrect boundary is the tool dispatcher. The simulation service already guards state with `RLock`, so worker-thread dispatch preserves its existing concurrency invariant.

**Alternatives considered**:

- Rewrite the live broker and service as async end-to-end: rejected as a broad API change across CLI, MCP, and execution callers.
- Run only account/favorites methods in threads: rejected because every shared tool reaches the same synchronous service and broker boundary.
- Remove the broker's active-loop guard: rejected because `asyncio.run()` cannot safely reuse a running loop.

## Decision 5: Refresh restored sessions before their first operation

**Decision**: A newly created `TradeRepublicSession` treats loaded cookies as unknown freshness and calls the existing web-session refresh before its first authenticated HTTP or websocket operation.

**Observed evidence**: A live account snapshot and favorites read first succeeded after CLI login, then the restored session returned `401`. A direct `GET /api/v1/auth/web/session` returned `200`; after the client persisted that refresh, fresh local MCP account and favorites tool calls both succeeded. `__init__` currently sets `_last_refresh = time.monotonic()` for any loaded cookie, incorrectly making an old or rejected cookie appear freshly validated. A regression test must require refresh before the first read.

**Tradeoff**: A broker operation through a new client may add one session-refresh HTTP request. This is preferred to treating stale authentication as fresh and returning a generic broker failure.

## Verification run (2026-12-08)

- The CLI session is saved in the selected private file store. A newly constructed live MCP server successfully called account snapshot and favorites. A fresh stdio MCP client using the Codex command and environment also initialized, listed ten tools, and completed both reads. The live session itself is therefore valid.
- The global OpenCode live server uses the same file-store path; `opencode mcp list` currently reports the live and simulation Trade Republic servers connected. The Codex live entry was re-registered with an explicit workspace `PYTHONPATH`, and `codex mcp list` reports it enabled. The already-attached Codex tool transport still returns `Transport closed`, so that application process must reload before the connected tool can be verified.
- Claude Code was authenticated and two isolated blind runs used Claude Sonnet 5.5 at medium effort. The first run identified missing indicator names in the MCP tool description; those names were added. The second run completed in 12 turns without permission denials, inspected the synthetic account and market data, and submitted no orders. It cited ASML's 13% gap below its 50/200-session averages and high volatility, SAP's position below its 10/50-session averages with negative MACD, and low-volume bars with a 2026-12-07 00:00 UTC timestamp. It made no preview or request-order call. A separate simulated preview for 12 SAP shares passed the risk gate, confirming the no-trade result came from the agent's decision, not a simulator rejection. The synthetic account remained at €10,000 cash with no P/L. The run measured no profitability. The MFI scale was corrected after the run; the agent explicitly said it had not relied on MFI, and the blind run was not repeated after the correction.
- Final focused session, broker, client, provider, market-data, live MCP, and simulation MCP tests: **40 passed**. Ruff, Import Linter (4 contracts kept, 0 broken), and `project-composition-check`: **passed**.
- Full suite: **2398 passed, 4 failed, 2 skipped, 116 subtests passed**. The four failures are unrelated post-fill tests using the fixed 2026-10-01 trade date; on 2026-12-08 the risk gate rejects those stale intents. No Trade Republic test failed.
