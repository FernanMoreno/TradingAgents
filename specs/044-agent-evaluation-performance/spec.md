# Feature Specification: Faster Trade Republic Agent Evaluation

**Feature Branch**: `main`<br>
**Created**: 2026-12-10<br>
**Status**: Implemented; final verification recorded in this feature directory<br>
**Input**: User requested that the slow 41-review Trade Republic simulation and agent research workflow be corrected.

## User Scenarios & Testing

### User Story 1 - Screen broadly and investigate selectively (Priority: P1)

As the simulation operator, I want the agent to screen positions and favorites with concise recent evidence and spend multi-year research only on decisions that may change the portfolio, so each review remains informed without returning years of candles for every candidate.

**Independent Test**: Inspect the evaluator and shared operator prompts for a compact one-year screen and a bounded five-year follow-up policy. Exercise the MCP tool in compact and full-history modes through both live and simulated services.

**Acceptance Scenarios**:

1. **Given** a scheduled portfolio review, **When** the agent screens a position or favorite, **Then** it requests one-year evidence without raw candle history and without repeating account/favorites context already read for that review.
2. **Given** a candidate can materially change the portfolio decision, **When** the agent deepens the thesis, **Then** it can request five-year indicators and full candles for a small shortlist, including up to five deep candidates in the normal flow.
3. **Given** an existing MCP consumer omits the new optional arguments, **When** it requests a research bundle, **Then** the current full-history and full-context behavior remains available by default.
4. **Given** the same research request is sent to live and simulated Trade Republic MCP servers, **When** either returns, **Then** both expose the same tool schema and response fields, and the simulated service uses no network or live credentials.

### User Story 2 - Avoid repeating research work inside a bundle (Priority: P1)

As an agent operator, I want one bundle request to reuse the identity and candle series it already fetched, so history and indicators do not trigger duplicate work or provider requests.

**Independent Test**: Instrument deterministic provider/service fakes and verify one identity resolution and one candle-history retrieval per bundle while returned quote, indicators, provenance, coverage gaps, and fingerprints remain valid.

**Acceptance Scenarios**:

1. **Given** a bundle request, **When** its history and indicators are built, **Then** the same selected candle series feeds both outputs.
2. **Given** a provider failure while fetching history, **When** the bundle is built, **Then** history and indicator coverage gaps are reported without leaking raw provider responses.
3. **Given** an explicit compact bundle request, **When** the returned payload is serialized, **Then** raw candles are absent while range, candle count, as-of, quote, indicators, dated research, and coverage gaps remain available.

### User Story 3 - See evaluation progress and avoid buffering the whole model stream (Priority: P1)

As the simulation operator, I want progress while reviews run and incremental processing of JSONL events, so the CLI remains informative and does not retain large tool responses for the entire evaluation turn.

**Independent Test**: Feed the runner a multi-event stream containing a large MCP result and a final response. Verify ordered progress events, bounded result metadata, fail-closed event validation, correct timeout/error behavior, and no retention of result bodies.

**Acceptance Scenarios**:

1. **Given** a multi-review evaluation, **When** each review starts and completes, **Then** the CLI reports its progress and elapsed time before printing the final report.
2. **Given** a slow model turn with MCP activity, **When** JSONL events arrive, **Then** the operator sees safe progress counters without private tool result content.
3. **Given** malformed JSONL, an unsupported event, or a timeout, **When** the streamed runner fails, **Then** it preserves existing sanitized failure behavior and terminates the child process.
4. **Given** a successful streamed turn, **When** the report is written, **Then** it preserves response, allowlisted tool metadata, result hashes/sizes, token usage, and whole-turn elapsed time.

## Edge Cases

- A candidate has fewer than 200 sessions; long SMA values remain unavailable rather than being inferred.
- The agent cannot find a material finalist; it may keep the existing portfolio and skip five-year bundle requests.
- A required holding is outside the favorite list; positions still receive the compact screen.
- A full-history bundle is explicitly requested by an MCP consumer and retains the current candle data.
- A live provider returns stale, malformed, or partial candles; existing validation and coverage-gap behavior remains intact.
- A JSONL line contains a large tool result; the runner processes events one at a time up to the configured 16 MiB line limit and stores only bounded metadata. An oversized line fails closed.
- The agent spends a long interval reasoning without emitting events; review-start progress remains visible and the configured per-turn timeout still applies.
- A user-supplied runner does not implement progress callbacks; evaluation behavior remains compatible.

## Requirements

### Functional Requirements

- **FR-001**: The shared agent policy MUST screen relevant holdings and favorites with recent data before requesting deeper histories.
- **FR-002**: The normal agent flow MUST reserve five-year full-history research for a shortlist of up to five decision-relevant candidates per review; it MUST permit holding-focused analysis and an explicit on-demand full-history request.
- **FR-003**: `tr_research_bundle` MUST accept optional controls to omit raw candles and repeated account/favorites context while retaining the existing full-data behavior when those controls are omitted.
- **FR-004**: Live and simulated MCP servers MUST expose identical names, argument schemas, defaults, and response fields for the bundle controls.
- **FR-005**: Both service implementations MUST calculate indicators from the already selected candle series used by the bundle and MUST NOT fetch that series twice per bundle.
- **FR-006**: Compact bundle responses MUST retain exact instrument identity, decision time, requested range, last quote, indicator values and coverage metadata, dated news/company evidence, and truthful coverage gaps.
- **FR-007**: Evaluation reviews MUST remain ordered by historical timestamp, preserve portfolio state, and fill orders only on later eligible candles.
- **FR-008**: The CLI MUST report review start/completion and elapsed time; progress output MUST omit private tool-result contents and credentials.
- **FR-009**: Codex JSONL processing MUST be incremental, retain only required response/usage/tool metadata, preserve the current allowlist and fail-closed behavior, and enforce the configured timeout.
- **FR-010**: Reports MUST retain total turn duration, token usage, tool result sizes/hashes, and enough tool timing evidence to distinguish MCP execution from model wait where the provider stream exposes it.
- **FR-011**: Full replay results, dates, account transitions, order checks, and fills MUST not change solely because progress reporting or streamed output handling was added.

### Key Entities

- **Research mode**: Recent compact screen or explicit full-history investigation, each with a truthful history-included marker and candle coverage metadata.
- **Agent review**: One timestamped decision with ordered portfolio state, tool metadata, provider usage, and elapsed time.
- **Progress event**: A safe review/tool status and elapsed time, excluding raw prompts, credentials, news payloads, and tool response bodies.

## Success Criteria

### Measurable Outcomes

- **SC-001**: On a representative five-year scenario, compact bundle mode returns at most 10% of the serialized size of the equivalent full-history bundle while preserving indicators and candle coverage metadata.
- **SC-002**: The shared five-year candidate bundle performs one candle-history retrieval and one identity resolution per request in both service implementations.
- **SC-003**: The normal agent prompt explicitly uses compact one-year screening and limits five-year full-history research to at most five shortlisted candidates per review.
- **SC-004**: Deterministic evaluator tests verify chronological decisions, simulated fills, orders, portfolio ledger, and report behavior remain intact when runner progress is enabled.
- **SC-005**: A streamed Codex run parses a large synthetic output event without storing the complete stdout stream or exposing result bodies in the returned trace.
- **SC-006**: CLI users receive a progress event at the start and end of every review; progress for streamed tool events contains no payload text.

## Assumptions

- The simulation continues to use GPT-6 Luna at high effort and the existing 41 scheduled historical reviews for a comparable performance pilot.
- One-year indicators are sufficient for the first screen; full raw candles remain available for deeper technical calculations.
- Existing MCP clients that do not pass new optional controls expect current full bundle behavior, so new controls default to the current behavior.
- Review-level chronology is required for portfolio correctness; only immutable, read-only work inside one bundle is reused.
- No live brokerage order is part of performance verification; real Trade Republic service changes are contract-tested with deterministic provider fakes.
