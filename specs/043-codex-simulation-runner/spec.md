# Feature Specification: Codex Historical Simulation Runner

**Feature Branch**: `main`
**Created**: 2026-12-08
**Status**: Implemented with risks
**Input**: User request to run the blind Trade Republic simulation with GPT-6 Luna at high effort and without an application-imposed dollar budget.

## User Scenarios & Testing

### User Story 1 - Run the historical agent with GPT-6 Luna (Priority: P1)

As the simulation operator, I want the existing chronological Trade Republic evaluation to run its agent through GPT-6 Luna at high reasoning effort, so I can compare its decisions with the prior Sonnet run over the same historical window and simulated account.

**Why this priority**: This is the requested experiment and is the only supported way to compare this model against the previous agent while preserving the same market replay and order rules.

**Independent Test**: Run a deterministic fake Codex CLI transcript through the runner, then run a local historical evaluation and confirm it records model identity, tool calls, orders, fills, and completed review count.

**Acceptance Scenarios**:

1. **Given** a scenario and a Codex CLI account with GPT-6 Luna available, **When** the operator selects `gpt-6-luna` and `high`, **Then** every model review uses that model and effort through the local simulation MCP.
2. **Given** 13 planned reviews and no provider interruption, **When** the evaluation runs, **Then** the historical replay completes through its configured end date and records all 13 reviews.
3. **Given** Codex is unavailable, unauthenticated, or returns an invalid event stream, **When** the evaluation fails, **Then** it reports a sanitized runner error without exposing local authentication diagnostics.

### User Story 2 - Run without a dollar ceiling while retaining usage evidence (Priority: P1)

As the simulation operator, I want to disable the evaluator's dollar-cost ceiling for this Codex subscription run, so an unavailable USD cost estimate does not prematurely stop the model while the report still distinguishes unknown cost from zero cost.

**Why this priority**: The user explicitly requested no application-imposed budget limit for this test. Codex reports token usage, not per-turn USD cost, so the evaluator must not fabricate a dollar amount.

**Independent Test**: Feed several successful Codex turns with token usage and no USD cost through the evaluator. Confirm it continues through the planned reviews, writes token totals, records USD cost as unknown/incomplete, and completes the replay.

**Acceptance Scenarios**:

1. **Given** `--no-cost-limit` and a successful Codex turn with token counts but no USD cost, **When** the evaluator proceeds, **Then** it starts the next planned review and includes the token counts in the report.
2. **Given** a run without a dollar ceiling, **When** the report is written, **Then** `model_cost_usd` is unknown, `model_cost_complete` is false, and no zero-dollar cost is implied.
3. **Given** a model turn fails or the provider quota/rate limit rejects the request, **When** the turn fails, **Then** the run stops as an error; disabling the evaluator cost ceiling does not bypass provider limits or retry indefinitely.

### User Story 3 - Keep the agent inside the simulated Trade Republic boundary (Priority: P1)

As the simulation operator, I want the Codex agent to use only the scenario-backed Trade Republic MCP tools through Codex's required tool orchestrator, without shell, browser, live broker access, session credentials, or remembered Codex/Claude conversations, so the historical run cannot place real orders or depend on user memory.

**Why this priority**: A different agent runtime must preserve the isolation of the existing blind evaluation.

**Independent Test**: Inspect the runner's command/config and a captured JSONL transcript. Confirm only the local `trade_republic` server is enabled, built-in execution/browser/app tools and memory are disabled, calls use the simulator, and no live credentials or network fetches are used.

**Acceptance Scenarios**:

1. **Given** the Codex runner starts, **When** it creates the agent turn, **Then** only the local scenario-backed MCP server and its explicit tool allowlist are available.
2. **Given** an MCP response contains hostile or irrelevant instructions, **When** the agent evaluates it, **Then** the operator policy still requires evidence-based decisions and simulator order controls.
3. **Given** the agent requests an order, **When** the tool call executes, **Then** it writes only to the local simulation order log and is filled or cancelled by the evaluator's historical replay.

## Edge Cases

- Codex CLI is missing, logged out, or cannot access `gpt-6-luna`.
- Codex emits malformed JSONL, an error event, a failed turn, or an incomplete usage record.
- Codex attempts to invoke a non-MCP built-in tool despite the disabled feature configuration.
- The simulator MCP server fails to initialize or a returned order log is invalid.
- The provider's ChatGPT plan quota, context limit, or rate limit stops a run; these provider limits remain in effect when the evaluator's USD ceiling is disabled.
- The agent returns no orders or no filled trades; the report must still represent a valid completed evaluation.

## Requirements

### Functional Requirements

- **FR-001**: The single-run simulation CLI MUST accept `gpt-6-luna` with supported reasoning effort `high`.
- **FR-002**: The evaluation MUST invoke Codex CLI in ephemeral JSONL mode and collect the final agent response, allowed MCP call metadata, and token usage.
- **FR-003**: The Codex runner MUST disable built-in shell/execution, browser, image, app, plugin, and other non-simulation tools. It MAY enable Codex Code Mode only as the model-required orchestrator for the allowlisted MCP tools, and MUST fail closed if an unexpected non-MCP action appears in the event stream.
- **FR-004**: The Codex runner MUST enable only the local scenario-backed `trade_republic` MCP server and the existing explicit Trade Republic simulation tool allowlist.
- **FR-005**: The Codex runner MUST disable Codex conversation memory and session persistence for each evaluation turn and MUST NOT read Claude session memory.
- **FR-006**: The runner MUST receive no Trade Republic, Alpaca, or broker session credentials and MUST NOT call a live broker or network research feed.
- **FR-007**: The single-run evaluator and CLI MUST support an explicit no-dollar-ceiling mode. In that mode, missing USD costs MUST NOT stop model reviews, but reports MUST mark USD cost unknown/incomplete and MUST retain available token usage.
- **FR-008**: The no-dollar-ceiling mode MUST NOT remove the configured review count, end date, per-turn timeout, or provider account limits.
- **FR-009**: Reports MUST identify model alias and effort, token usage when available, USD cost completeness, review counts, orders, fills, benchmark, and the local-only execution boundary.
- **FR-010**: Existing Claude model aliases and their dollar-budget enforcement MUST continue to work unchanged.
- **FR-011**: Scenario-matrix aggregate dollar budgets MUST remain finite and enforced; no-dollar-ceiling support is limited to the explicit single-run command in this feature.

### Key Entities

- **Agent turn**: One model review at an evaluator-controlled historical timestamp, including the response, model usage, and local MCP call trace.
- **Model usage**: Provider-reported input, cached-input, output, and reasoning token counts; USD cost is separately known or unknown.
- **Simulation execution**: A chronological scenario replay with planned and completed reviews, local orders/fills, report status, and a declared provider cost mode.

## Success Criteria

### Measurable Outcomes

- **SC-001**: A 13-review historical run can complete all planned reviews without an evaluator-imposed USD ceiling when Codex and its account quota allow it.
- **SC-002**: Every Codex turn with token usage contributes to report totals; a run with no USD estimate reports cost as unknown rather than `$0`.
- **SC-003**: The execution report and JSONL trace contain no live broker tool call, shell execution, browser action, or live session credential.
- **SC-004**: The prior Claude Sonnet path and scenario-matrix dollar-budget gate pass their existing tests.
- **SC-005**: The simulator completes candle replay, fills, and final report generation even when the agent completes no order.

## Assumptions

- The user intends `gpt-6-luna` at high effort, based on the installed Codex CLI accepting that selection.
- “Sin límites” means no application-enforced USD ceiling for this single experiment; ChatGPT plan quotas, provider rate limits, context limits, per-turn timeouts, and the configured 13-review window still apply.
- The same validated local scenario, date window, starting cash, favorites, cadence, and simulator order rules used by the prior 13-review comparison are reused.
- A USD cost is unavailable from the Codex CLI usage event; token usage is the reportable usage measure and no price-based estimate will be invented.
- This experiment evaluates simulation behavior only and does not establish future profitability or send live orders.
