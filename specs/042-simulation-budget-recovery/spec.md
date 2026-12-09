# Feature Specification: Simulation Budget Exhaustion Recovery

**Feature Branch**: `main`
**Created**: 2026-12-08
**Status**: Draft

## Input

The 13-step blind Trade Republic simulation stopped on its final Claude turn with a generic runner error. The runner discarded the CLI's structured budget-exhaustion result, and the evaluator removed all temporary progress instead of writing a usable report.

## User Scenarios & Testing

### User Story 1 - Finish a replay when model budget runs low (Priority: P1)

As a simulation operator, I want the evaluator to stop requesting model turns before the remaining budget is too small and still finish the historical replay, so a long run produces a usable, clearly marked report rather than losing all completed work.

**Independent Test**: Use a deterministic runner with a small total budget. Verify no new turn starts below the configured reserve, earlier decisions and orders remain in the output, the replay reaches its configured end, and the report states why the agent stopped.

**Acceptance Scenarios**:

1. **Given** the remaining model budget is below the per-turn reserve, **When** another review timestamp is reached, **Then** the evaluator makes no model call, records the budget stop, and completes the market replay.
2. **Given** the Claude CLI emits its structured maximum-budget error after returning partial tool events and a cost, **When** the evaluator handles that turn, **Then** it records the reported cost, preserves valid simulator order requests already written, prevents further model calls, and writes the final report.
3. **Given** a budget error has no reported cost, **When** the evaluation is finalized, **Then** the report marks model cost incomplete and the reason for the stop; a scenario matrix does not assume the remaining aggregate budget is known.
4. **Given** an unrelated Claude CLI failure, **When** the runner exits, **Then** it remains a failure and does not mislabel it as budget exhaustion.
5. **Given** any stop reason, **When** the run is reported, **Then** successful decision count excludes the failed/incomplete turn while model spend includes every known turn cost.

## Edge Cases

- The CLI returns exit status 1 with `error_max_budget_usd` and a cost higher than that turn's configured ceiling.
- The budget-exhausted turn wrote a simulated order before failing to produce a final answer.
- The CLI omits `total_cost_usd`; aggregate spend is then unknown.
- The remaining budget is exactly equal to the reserve.
- A later historical candle fills an order placed before the agent stopped.
- Authentication, timeout, malformed stream, or MCP failure must not be reclassified as budget exhaustion.

## Requirements

### Functional Requirements

- **FR-001**: Before starting a model turn, the evaluator MUST compare remaining aggregate budget with a configurable minimum per-turn reserve.
- **FR-002**: When remaining budget is below the reserve, the evaluator MUST stop future model calls, continue the local market replay, and write a report containing all completed state and decisions.
- **FR-003**: The runner MUST recognize the Claude CLI's structured maximum-budget result even when the process exit code is non-zero.
- **FR-004**: A structured budget-exhaustion result MUST retain reported cost, model identity, tool calls, and duration without exposing raw stderr or authentication diagnostics.
- **FR-005**: The evaluator MUST process and validate any simulator order log written during an incomplete budget-limited turn before stopping further model calls.
- **FR-006**: Reports MUST identify whether agent reviews completed or stopped for insufficient budget / CLI budget exhaustion, distinguish successful decisions from incomplete attempts, and include all known model costs.
- **FR-007**: Unknown model cost MUST remain explicitly unknown and prevent scenario-matrix orchestration from treating the remaining aggregate budget as available.
- **FR-008**: Non-budget runner failures MUST retain failure behavior and MUST NOT be presented as a completed budget-limited evaluation.
- **FR-009**: All evaluation calls MUST remain isolated to the local scenario-backed Trade Republic MCP; this change MUST NOT enable live broker access or pass live credentials.

## Success Criteria

- **SC-001**: A deterministic evaluation with insufficient remaining reserve finishes its market replay and writes a readable report with no additional runner call.
- **SC-002**: A simulated `error_max_budget_usd` turn exits the evaluator without losing prior decisions, reported spend, or valid simulator orders.
- **SC-003**: Report decision counts exclude incomplete turns, while model cost includes every reported charge and marks missing charges incomplete.
- **SC-004**: Existing successful evaluations and scenario-matrix budget behavior remain compatible.
- **SC-005**: No live broker or network access is introduced by this recovery path.

## Assumptions

- The Claude Code stream JSON `result.subtype` value `error_max_budget_usd` is the authoritative discriminator for this budget failure.
- The minimum per-turn reserve is a preflight guard, not a guarantee of exact provider cost; any reported overrun must be shown rather than hidden.
- A budget-limited replay remains useful when the agent stops trading but existing simulator orders continue through the remaining historical candles.

## Out of Scope

- Retrying a failed Claude turn, since it may duplicate simulated order requests or spend additional money.
- Changing live Trade Republic execution, risk policy, or credentials.
- Claiming profitability from a partial evaluation.
