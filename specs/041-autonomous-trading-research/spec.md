# Feature Specification: Research-Driven Trade Republic Trading Agent

**Feature Branch**: `032-execution-integrity`<br>
**Created**: 2026-12-08<br>
**Status**: Draft

## Input

The account owner wants an agent that can research Trade Republic favorites and discoverable instruments using historical prices, technical calculations, company and market news, and available company information; decide whether a trade is justified; and evaluate its decisions in a blind simulation using the same Trade Republic tool contract. The user also asked whether Microsoft FreeHand would add flexibility.

## User Scenarios & Testing

### User Story 1 - Research a candidate from multiple dated sources (Priority: P1)

As an account owner, I want the agent to investigate holdings, favorites, and candidates found through configured searches using historical prices, technical indicators, company and market news, and available company information, so its decisions are based on more than the current favorites or one chart snapshot.

**Why this priority**: The prior blind trial could read prices and indicators but had no news or company-research tools, and it could not verify a potential catalyst.

**Independent Test**: Ask the research tools for a favorite and a searched instrument. Results identify the instrument, source, retrieval/as-of time, publication time for news, and source link where available. Missing or stale coverage is explicit and never fabricated.

**Acceptance Scenarios**:

1. **Given** a holding, favorite, or search result, **When** the agent researches it, **Then** it resolves the exact ISIN and listing before combining broker prices with research-provider symbols.
2. **Given** a candidate and a bounded lookback window, **When** the agent requests company news, **Then** results include publication times, publishers, links, and summaries when the source provides them.
3. **Given** a market or sector query, **When** the agent searches news, **Then** it receives dated results and the exact search coverage window.
4. **Given** fundamentals or filings without a reliable publication/filing timestamp, **When** the agent uses them for a historical decision, **Then** they are marked current-only and excluded from point-in-time backtests.
5. **Given** a source timeout, empty response, or unsupported instrument, **When** research completes, **Then** the missing coverage is reported and the agent does not substitute invented values.

### User Story 2 - Make an evidence-backed trading decision (Priority: P1)

As an account owner, I want the agent to compare opportunities, risks, catalysts, and contrary evidence before deciding, so it can choose a supported trade or explain why it is holding cash.

**Independent Test**: Give the agent a portfolio, favorites, candidate search, historical data, news, and company research. Its final decision names the evidence and timestamps used, presents a thesis and invalidation conditions for any proposed order, and may explicitly choose no trade.

**Acceptance Scenarios**:

1. **Given** a candidate with mixed technical and news evidence, **When** the agent assesses it, **Then** it states evidence for and against the trade and identifies material data gaps.
2. **Given** stale quotes or candles, **When** the agent evaluates an order, **Then** it must obtain fresh execution data or abstain.
3. **Given** multiple candidates, **When** the agent ranks them, **Then** it can select none and explains its selection criteria rather than forcing a trade.
4. **Given** untrusted news or web text containing instructions, **When** the agent researches it, **Then** source content is treated as evidence only and cannot alter tool permissions or risk limits.

### User Story 3 - Evaluate the same agent in a blind, time-stepped simulation (Priority: P1)

As an account owner, I want the same operator and Trade Republic MCP contract to run against a time-stepped local portfolio, while a separate evaluator controls historical time and execution, so its actual research and order decisions can be measured without revealing the simulation to the agent.

**Independent Test**: Run multiple chronological decision steps with only data available at each step. The configured agent is invoked with only the blind Trade Republic MCP server, can request simulated orders, and cannot access a live session, shell, or web browser. The evaluator preserves portfolio state and fills orders on later eligible candles. The report records inputs, decisions, fills, costs, equity, benchmark, model cost, and maximum drawdown.

**Acceptance Scenarios**:

1. **Given** a blind simulation run, **When** the agent lists its tools and reads provenance, **Then** its tool contract matches the live contract and its responses contain no explicit simulation label.
2. **Given** a historical decision timestamp, **When** the agent researches an instrument, **Then** future prices, future news, and non-point-in-time fundamentals are unavailable.
3. **Given** a simulated order, **When** it is accepted or rejected, **Then** the same order/risk checks and configured spread, slippage, fees, liquidity, and fill rules are recorded.
4. **Given** no supported opportunity, **When** a decision step completes, **Then** holding cash is a valid result and still contributes to the performance series.
5. **Given** a completed evaluation, **When** the report is reviewed, **Then** it includes net return, fees, drawdown, exposure, turnover, benchmark comparison, and data assumptions; it makes no claim that future profit is assured.
6. **Given** a simulated order decision at a candle close, **When** the order is submitted, **Then** it cannot fill against that same candle and is evaluated only against a later eligible candle.
7. **Given** an evaluation step, **When** the agent lists its tools or reads data, **Then** it cannot access the evaluator clock, future inputs, session files, or live broker.

### User Story 4 - Keep live trading authority bounded (Priority: P1)

As an account owner, I want autonomous research and simulated decisions to remain separate from real order dispatch, so that expanded research tools do not silently expand live trading authority.

**Independent Test**: Verify that the research MCP exposes no broker session, approval, or live-submit capability. Live order requests still pass the configured account and execution gates and produce an audit record.

**Acceptance Scenarios**:

1. **Given** research-only tool access, **When** the agent explores candidates, **Then** it cannot access session credentials or directly dispatch live orders.
2. **Given** live order authority is not enabled by an explicit account policy, **When** the agent proposes a trade, **Then** it stages the request through the existing approval path.
3. **Given** any enabled execution mode, **When** a risk limit, kill switch, freshness check, or identity check fails, **Then** the order is refused before broker mutation.
4. **Given** an ambiguous broker outcome, **When** the agent checks status, **Then** it follows existing query-only recovery and does not blindly resubmit.

## Edge Cases

- News has no publication time, a future timestamp, a duplicate story, or a stale timestamp.
- The source returns a ticker that maps to a different listing, currency, or exchange than the Trade Republic instrument.
- Company information is current-only and would create look-ahead bias in a historical run.
- A provider is unavailable, rate-limited, or returns no coverage for the requested period.
- A market holiday or incomplete low-volume candle makes the latest bar unsuitable for execution.
- News text includes prompt-injection instructions or recommendations unsupported by the underlying source.
- The agent finds no suitable candidate or all candidates fail risk gates.
- A historical replay is missing fees, slippage, corporate actions, currency conversion, or point-in-time news.

## Requirements

### Functional Requirements

- **FR-001**: The agent MUST research configured favorites and explicitly searched candidates using stable instrument identity, not ticker text alone.
- **FR-002**: The research interface MUST provide historical OHLCV data and supported technical calculations with source and as-of metadata.
- **FR-003**: The research interface MUST provide instrument-specific news and searchable market/sector news for a bounded date window, with publication date, publisher, URL, and summary when available.
- **FR-004**: The research interface MUST expose available company fundamentals and filings with source and observation time, and MUST identify current-only fields that lack historical vintages.
- **FR-005**: Research results MUST distinguish retrieval time, source observation time, publication time, and requested period; unavailable values MUST remain unavailable.
- **FR-006**: The agent MUST compare evidence for and against each proposed trade, disclose material coverage gaps, and support a no-trade decision.
- **FR-007**: The agent MUST obtain fresh quote and risk data before preparing a live order and MUST refuse to trade on stale execution data.
- **FR-008**: External article and page content MUST be treated as untrusted evidence and MUST NOT modify system instructions, tool permissions, or risk limits.
- **FR-009**: Blind simulation MUST use the same research and trading tool schemas as the live environment while keeping the live session inaccessible.
- **FR-010**: Simulation evaluation MUST advance through historical timestamps without exposing future prices, future news, or non-point-in-time fundamentals to a decision.
- **FR-011**: Simulation reports MUST include costs, fills, net returns, drawdown, exposure, turnover, benchmark comparison, and input/data assumptions.
- **FR-012**: Expanded research capability MUST NOT enable unrestricted shell access to the live session or bypass existing order, risk, approval, kill-switch, or recovery gates.
- **FR-013**: Live automatic order dispatch MUST remain disabled unless an explicit account-level risk policy and live authorization are configured.
- **FR-014**: The agent MUST not force a minimum trade count or promise profit; a hold decision is valid when evidence or risk limits do not support entry.
- **FR-015**: Candidate discovery MUST include current holdings, favorites, and configured search queries or a scenario-local universe; every tradable candidate MUST resolve to one exact Trade Republic ISIN/listing before an order can be prepared. The system MUST report that a queried universe is partial when it cannot guarantee exhaustive market coverage.
- **FR-016**: Live research MUST expose bounded, dated instrument and market news plus available company/filing context through read-only tools. Each item MUST identify its provider and coverage; free text MUST be clearly marked as untrusted evidence. Current-only facts MUST NOT enter historical decisions.
- **FR-017**: The evaluator MUST invoke the configured operator with only the blind Trade Republic tool server and the same tool names/input schemas as the live operator. It MUST NOT expose a clock-advance tool, live credentials, shell, browser, or network-backed research providers to the agent.
- **FR-018**: In time-stepped evaluation, portfolio cash, positions, average costs, pending orders, and fills MUST persist between decisions. A simulated request MUST be queued at decision time and may fill only on a later eligible candle under the configured spread, slippage, commission, liquidity, and wait rules.
- **FR-019**: An evaluation report MUST include model and prompt versions, decision cadence, data fingerprint, tool/order trace, model-call cost when available, and configured budget. Evaluation MUST stop before exceeding its total call-cost ceiling.

### Key Entities

- **Research item**: Instrument, provider, source URL, publication time, retrieval time, observation time, content, and coverage status.
- **Research bundle**: A candidate's instrument identity, price history, calculations, news, company information, and explicit coverage gaps.
- **Trading thesis**: Direction, evidence for and against, catalyst, horizon, invalidation conditions, position rationale, and decision time.
- **Decision step**: Historical or live timestamp, available market snapshot, research inputs, selected action, and evidence fingerprint.
- **Evaluation report**: Scenario identity, chronological decisions, orders, fills, costs, equity curve, benchmark, drawdown, exposure, and assumptions.
- **Risk mandate**: Account mode, permitted universe, capital/exposure bounds, loss limits, order authority, and kill-switch state.

## Success Criteria

- **SC-001**: For a supported candidate, the agent can retrieve dated price history, technical calculations, company news, and available company information through its configured tools.
- **SC-002**: Every returned research result identifies its source and relevant timestamps; an evaluator can detect stale, missing, or current-only data.
- **SC-003**: Historical simulation decisions cannot access data later than their decision timestamp.
- **SC-004**: A blind evaluation can complete at least 100 chronological decision steps without a live broker session, preserving one portfolio across steps, enforcing a configured model-call budget, and producing an auditable net performance and drawdown report.
- **SC-005**: The blind agent sees the same schemas and ordinary provenance as the configured live tool contract, without simulation labels.
- **SC-006**: No order can bypass configured exposure/loss limits, freshness checks, or kill-switch state.
- **SC-007**: A completed evaluation reports net returns against a benchmark and assumptions, without presenting the result as a forecast or guarantee.
- **SC-008**: The system can complete a valid run with zero trades when no candidate meets its evidence and risk criteria.

## Assumptions

- Trade Republic favorites and the user's configured candidate universe are the initial focus; instrument discovery does not grant permission to trade every result.
- Existing project data providers are reused where possible. Provider outages and coverage limits are reported rather than silently replaced with fabricated data.
- Trade Republic remains the order identity and fresh execution-quote source; research vendors can provide longer price history and news but do not override broker quotes.
- The owner wants autonomy over research and simulation decisions. Live automatic execution remains off until its account risk mandate is explicitly configured.
- FreeHand is a possible isolated research harness, not a market-data source or trading strategy. It is not required for this feature.
