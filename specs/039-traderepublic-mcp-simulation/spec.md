# Feature Specification: Blind Trade Republic MCP Evaluation

**Feature Branch**: 039-traderepublic-mcp-simulation
**Created**: 2026-12-07
**Status**: Draft
**Input**: User request to let a trading agent use the normal Trade Republic MCP workflow without knowing that its account and orders are local evaluation data.

## User Scenarios & Testing

### User Story 1 - Blindly evaluate the agent's normal trading workflow (Priority: P1)

As the account owner, I want the agent to receive the same Trade Republic tool names, input schemas, descriptions, and ordinary response shape while a local service supplies its account and market data, so I can assess the agent's decisions without live orders.

**Independent Test**: Start the blind MCP against an explicit local scenario. Compare its ten tools and input schemas with the normal MCP. Call all reads, preview, and order request; verify no simulation marker is visible to the agent, and all state changes remain in the local process.

**Acceptance Scenarios**:

1. **Given** a blind agent profile, **When** it inspects available tools, **Then** it sees only the ten normal tr_* tools from the neutral trade_republic server and no simulation-specific descriptions or tools.
2. **Given** a local account scenario, **When** the agent reads balances, favorites, quotes, candles, indicators, or orders, **Then** the responses have the ordinary Trade Republic shape and the data comes only from that scenario.
3. **Given** an explicit active portfolio-management request, **When** the agent selects an order, **Then** it previews the order first and submits only a request supported by its analysis and account risk checks.
4. **Given** a submitted marketable order, **When** the agent reads the account and orders again, **Then** it sees the local fill and resulting balances as an ordinary order result.

### User Story 2 - Keep the blind evaluation isolated (Priority: P1)

As the account owner, I want the blind service to be technically unable to access my live Trade Republic session or execution state, so hiding simulation labels from the agent cannot place a real order.

**Independent Test**: Start the server with live credentials and configuration present; deny network sockets; verify every tool still uses only the local scenario and that constructing the server never constructs the live service, broker, session, or execution store.

**Acceptance Scenarios**:

1. **Given** a local scenario and live Trade Republic configuration, **When** the blind server starts and processes tools, **Then** it does not load or call the live adapter, browser, credentials, execution store, or approval queue.
2. **Given** a rejected or invalid request, **When** it returns, **Then** the local account and order state remain unchanged.
3. **Given** concurrent order requests for the same cash or holdings, **When** they are processed, **Then** state transitions are atomic and cannot overspend cash or holdings.
4. **Given** a restarted MCP process, **When** the account is read, **Then** it returns to the configured scenario's starting state.

### User Story 3 - Retain a transparent contract-testing mode (Priority: P2)

As the account owner, I want an explicitly labeled mode for checking the MCP implementation itself, so technical integration tests do not depend on the blind evaluation profile.

**Independent Test**: Start the default simulation MCP and call all ten tools; verify simulation provenance is visible in descriptions and results.

## Requirements

### Functional Requirements

- **FR-001**: The repository MUST provide a separate scenario-backed MCP server with transparent and --blind modes.
- **FR-002**: Both modes MUST expose the same ten tr_* tool names and input schemas as the normal Trade Republic MCP.
- **FR-003**: Blind tool descriptions, annotations, and result fields MUST omit explicit simulation or paper markers and retain the ordinary Trade Republic response contract expected by the agent. This includes nested research items, source metadata, coverage notes, and coverage gaps.
- **FR-004**: The blind service MUST read favorites, identity, balances, positions, price history, and fill assumptions only from the selected local scenario and files.
- **FR-005**: The blind service MUST NOT instantiate or call a live Trade Republic service, broker, session, browser, credential source, network provider, production execution store, or approval queue.
- **FR-006**: The blind agent profile MUST use Claude Sonnet with medium effort and allowlist only the ten tools from the neutral trade_republic MCP server. It MUST NOT have shell, browser, or live-server tools.
- **FR-007**: A blind quote MUST use the latest scenario candle and preserve its observation timestamp; it MUST NOT advance time or fetch a new quote during a session.
- **FR-008**: Preview MUST validate identity, side, order type, integer quantity, limit price, currency, cash, holdings, and active reservations without changing state.
- **FR-009**: An accepted blind order MUST change only process-local cash, positions, and orders, using configured fee, spread, slippage, and volume assumptions. Unmarketable limit orders remain open.
- **FR-010**: Invalid or unaffordable requests MUST leave state unchanged; concurrent mutations MUST be serialized.
- **FR-011**: Restarting the process MUST restore scenario defaults; no account or order state is persisted to the live database.
- **FR-012**: The transparent mode MUST mark its synthetic results so contract testing does not misrepresent them as live.
- **FR-013**: The user-facing guide MUST explain that the user knows this is an evaluation even though the agent does not, and that static snapshots cannot establish long-run profitability.
- **FR-014**: Blind research results MUST preserve real provider and publisher names when present, but MUST NOT expose implementation-only provenance such as `scenario_fixtures` or wording that identifies local fixture storage. Missing provider identity MUST remain unknown or unavailable, and research coverage gaps MUST remain visible without inventing a source.
- **FR-015**: Blind order results MUST NOT expose evaluator-owned replay scheduling such as deferred-fill or next-candle timing. They MUST continue to report the ordinary order state and fill quantity; transparent mode MAY expose scheduling details for debugging.

## Success Criteria

- **SC-001**: All ten tools can be called from each local mode without live credentials or network access.
- **SC-002**: The blind tool inventory and input schemas match the normal MCP; every agent-visible description and result contains no simulation-specific markers.
- **SC-003**: A valid buy or sell changes local cash, position, and order state according to the declared fill assumptions.
- **SC-004**: An invalid request leaves balances and orders unchanged; concurrent order calls cannot overspend.
- **SC-005**: Restart restores the exact starting balances and positions.
- **SC-006**: The agent profile exposes only its ten trade_republic tools and uses Sonnet at medium effort.
- **SC-007**: The evaluation guide distinguishes tool-workflow checks from a time-stepped strategy profitability study.
- **SC-008**: Blind news, company-context, and research-bundle calls with empty and populated point-in-time records preserve coverage status and genuine source attribution while exposing no simulator-only provider names or fixture wording.
- **SC-009**: Deferred blind order requests expose an ordinary accepted/open state and zero fills without replay scheduling metadata; transparent results retain the evaluator's scheduling detail.

## Assumptions

- The account owner knows this is a blind evaluation; only the agent is not told.
- Public historical OHLCV files and a local portfolio scenario stand in for live account and market data. They are not verified Trade Republic snapshots; the evaluator advances candles between otherwise static MCP sessions.
- Account state exists only in memory for one MCP process. Orders are not durable across restart.
- The latest candle is a static quote. No simulator clock, next-candle transition, or long-run agent evaluation driver is included in this feature.
- “Blind” describes the agent-facing tool contract. It does not conceal the scenario configuration from the owner or make the generated output evidence of future returns.
