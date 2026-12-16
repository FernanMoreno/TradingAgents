# Feature Specification: Read Trade Republic Account and Favorites Through MCP

**Feature Branch**: `040-traderepublic-file-session`

**Created**: 2026-12-07

**Status**: Draft

**Input**: User asked to correct `BrokerError` after starting Trade Republic CLI sign-in and make account balances and favorites available to the trading MCP without sharing authentication details in chat.

## User Scenarios & Testing

### User Story 1 - Reuse an authenticated private session from MCP (Priority: P1)

As the account owner, I want my global Trade Republic MCP clients to use the private session created by CLI sign-in, so account and favorites reads work without storing my phone number in each MCP configuration.

**Why this priority**: Account and favorites reads are the first live broker operations needed by the requested agent workflow. The current MCP process fails before it can read them.

**Independent Test**: Sign in once using the CLI and the private file session store, then start the live MCP with that session file and no phone configured. Call the account snapshot and favorites tools and verify that both succeed without returning session credentials.

**Acceptance Scenarios**:

1. **Given** a valid private session file, **When** a live MCP starts without a configured phone number, **Then** account and favorites reads use that session and return their normal response shapes.
2. **Given** a successful CLI sign-in, **When** the MCP process is restarted with the same private session file, **Then** the authenticated read tools remain available without repeating sign-in.

### User Story 2 - Keep sign-in details private (Priority: P1)

As the account owner, I want the phone number to be needed only for CLI sign-in and not stored in MCP client configuration, while PINs and verification codes remain transient.

**Why this priority**: The phone number is personal information, and PINs, verification codes, and session cookies must not be copied into chat or ordinary client settings.

**Independent Test**: Inspect MCP configuration keys without printing values, verify it contains only the private session-store selection and path, and confirm CLI sign-in still requires a phone while never persisting the PIN or verification code.

**Acceptance Scenarios**:

1. **Given** a file-backed session, **When** the live MCP is configured, **Then** no phone number, PIN, verification code, or session cookie is present in any MCP client configuration.
2. **Given** a CLI sign-in attempt without a phone number, **When** sign-in starts, **Then** it stops with a clear setup error before requesting the PIN or contacting the broker.

### User Story 3 - Normalize current account and watchlist responses (Priority: P1)

As the account owner, I want the MCP to normalize the payload shapes currently returned by Trade Republic, so account and favorite reads do not fail on schema changes.

**Why this priority**: The phone-free session path reaches the broker, but the live API currently returns cash arrays and flattened watchlist instrument fields that the provider does not accept.

**Independent Test**: Provider fixtures matching the observed current `cash`, `availableCash`, `compactPortfolioByType`, and watchlist-item response shapes normalize into the existing domain models. Ambiguous cash rows fail closed.

**Acceptance Scenarios**:

1. **Given** current cash and available-cash rows, **When** the account snapshot is read, **Then** it pairs a unique account-currency row and exposes total and available cash separately.
2. **Given** `compactPortfolioByType` categories, **When** an account snapshot is read, **Then** positions are flattened from each category without treating categories as position rows.
3. **Given** watchlist items with flattened keys such as `core.tickerSymbol`, **When** favorites are read, **Then** the provider returns instrument identities with the expected ticker and name.
4. **Given** cash rows with missing, mismatched, or ambiguous currency/account identity, **When** an account snapshot is read, **Then** the provider fails closed without inventing a balance.
5. **Given** a position has `averageBuyIn` but no unambiguous instrument currency, **When** an account snapshot is read, **Then** the position and quantity are returned with `average_price` unavailable; the provider does not guess currency or reject the whole snapshot.
6. **Given** an instrument has `notionalCurrency` and complete listing metadata, **When** every listing currency agrees, **Then** the provider may use that currency for a currencyless `averageBuyIn`; conflicting or incomplete listing currencies keep `average_price` unavailable.

### User Story 4 - Run blocking service calls safely from MCP (Priority: P1)

As a live or simulated MCP client, I want synchronous service operations to run outside the MCP event loop, so the broker can manage its own asynchronous Trade Republic connection without failing at the tool boundary.

**Why this priority**: Direct provider reads succeed, but invoking the live tool through FastMCP runs the synchronous broker inside an active loop; the broker rejects nested `asyncio.run()` and the tool returns `BrokerError`.

**Independent Test**: Call the MCP account and favorites tools with a test service that asserts it is not executing on the event-loop thread, then call the freshly constructed live MCP tools with the private session.

**Acceptance Scenarios**:

1. **Given** any synchronous service operation, **When** its MCP tool is invoked, **Then** it runs in a worker thread and returns its structured result.
2. **Given** a service error, **When** an MCP tool reports it, **Then** the error remains sanitized and does not expose broker response bodies or authentication data.
3. **Given** the shared simulated service, **When** its MCP tools run in worker threads, **Then** its existing lock continues to protect concurrent account/order state.

### User Story 5 - Revalidate persisted sessions on a new client (Priority: P1)

As a live MCP client, I want a restored session to refresh before its first authenticated operation, so a saved cookie is not mistaken for a currently valid session.

**Why this priority**: Trade Republic returned `401` for the restored cookie; its web-session refresh endpoint returned `200`, after which the same account and favorites tools succeeded.

**Independent Test**: Load a persisted session through a new client, assert the refresh endpoint is called before the account endpoint, and verify refreshed cookies are persisted without exposing them.

## Edge Cases

- The configured session file does not exist or is empty.
- The session file has permissions broader than owner-only.
- The file is malformed or contains an expired session.
- A keyring store is selected without a phone number.
- The CLI is used to sign in with file storage while the MCP is configured for a different file path.

## Requirements

### Functional Requirements

- **FR-001**: The live MCP MUST be able to load an authenticated file-backed session without a phone number in its environment or client configuration.
- **FR-002**: The file-backed session MUST remain owner-only and retain the existing permission checks.
- **FR-003**: CLI sign-in MUST require a valid phone number and MUST continue to keep PINs and verification codes out of persistent storage.
- **FR-004**: Keyring-backed sessions MUST continue to use the configured phone number as their account key.
- **FR-005**: Missing, malformed, unsafe, or expired file-backed sessions MUST fail with an actionable error that does not reveal cookies or response bodies.
- **FR-006**: Global Codex, Claude, and OpenCode live MCP entries MUST use the same configured private session file without storing the phone number.
- **FR-007**: The isolated simulation MCP configuration and service MUST remain unchanged by live-session setup.
- **FR-008**: The provider MUST support the current `cash` list response and obtain trading-available funds from the `availableCash` topic; it MUST NOT confuse total cash with available cash.
- **FR-009**: Cash rows MUST be paired by currency and, when present, account number. Missing or ambiguous rows MUST fail closed.
- **FR-010**: The provider MUST flatten positions from `compactPortfolioByType.categories[].positions[]` and accept the current `netSize` and `averageBuyIn` field names. It MUST leave `average_price` unavailable when the amount has no explicit currency and instrument currency cannot be established unambiguously. It MAY use `notionalCurrency` only when listing metadata is absent or every listing has the same currency; it MAY infer currency from listings only when every listing agrees. It MUST NOT select one currency from conflicting or incomplete listings.
- **FR-011**: Instrument normalization MUST accept both nested `core` objects and flattened dotted fields such as `core.tickerSymbol` and `core.shortName`.
- **FR-012**: Shared live and simulation MCP tools MUST invoke synchronous service methods outside the MCP event loop so broker adapters that manage their own async resources can run safely.
- **FR-013**: A newly constructed client MUST refresh a restored session before its first authenticated request; loading cookies MUST NOT be treated as evidence that the remote session is fresh.
- **FR-014**: The MCP launcher MUST pass the configured private session-file path to the live server while continuing to exclude unrelated client credentials.

### Key Entities

- **Trade Republic session**: Authenticated device identity and session cookies used by the live read client.
- **Session storage selection**: The configured secure store and, for file storage, its private path.
- **MCP client entry**: A client-specific launcher configuration for the live Trade Republic server.

## Success Criteria

### Measurable Outcomes

- **SC-001**: After CLI sign-in, both account and favorites reads succeed from a restarted MCP process with no phone number stored in its configuration.
- **SC-002**: Invalid or absent file sessions produce an actionable error without exposing any session cookie, PIN, or verification code.
- **SC-003**: The session file remains owner-only, and CLI sign-in still requests its phone number before requesting a PIN.
- **SC-004**: The blind and transparent simulation MCP entries retain their existing commands, environment, tool set, and data source.
- **SC-005**: Regression fixtures matching the observed current account and watchlist response shapes produce valid domain snapshots without exposing account identifiers.
- **SC-006**: Ambiguous or currency-mismatched cash payloads are rejected instead of being silently summed or substituted.
- **SC-007**: Current live MCP account and favorites calls succeed through the MCP tool boundary after session and host configuration are loaded.
- **SC-008**: Simulation MCP tools continue to serialize concurrent state operations through the simulator's existing lock.
- **SC-009**: A restored session is refreshed before the first account or websocket operation in a newly constructed client.
- **SC-010**: A position with a currencyless `averageBuyIn` remains in the snapshot with its quantity intact, `average_price` unset, and no fabricated equity when market value is absent.
- **SC-011**: A restarted live MCP process can load the configured owner-only session file through the launcher without a phone, PIN, verification code, or cookie in client configuration.

## Assumptions

- The account owner completes CLI sign-in locally and does not send their phone number, PIN, or verification code in chat.
- MCP clients run in the same WSL environment and can access the same owner-only session file.
- A valid session cookie and device identifier are sufficient for authenticated reads; the phone number is needed for sign-in and keyring account lookup only.
- Current Trade Republic endpoints are private and can change. Support is based on observed response shapes and regression fixtures; unsupported or ambiguous shapes fail closed.
