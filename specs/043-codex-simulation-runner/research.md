# Research: Codex Historical Simulation Runner

## Decision 1: Use Codex CLI with the existing local MCP simulator

**Decision**: Run `codex exec --json` from an isolated per-review directory and configure one required stdio MCP server named `trade_republic`, launched with `tradingagents.traderepublic_sim_mcp_server` and the evaluator-owned scenario/state/order paths.

**Rationale**: Codex CLI 0.174.0 is installed and authenticated with ChatGPT; a read-only smoke turn accepted `gpt-6-luna` at high effort. The current evaluator already owns historical time, cash/positions, pending orders, and fills, so a provider adapter preserves those contracts.

**Alternatives considered**:

- Keep Claude and only remove the `$2` cap: rejected because the user specifically requested GPT-6 Luna.
- Call the Responses API directly: rejected for this run because it would require API-key/API billing configuration and a different integration path despite an authenticated Codex CLI already being available.
- Use a live Trade Republic MCP: rejected because historical evaluation must remain scenario-backed and credential-free.

## Decision 2: Report tokens, not invented USD cost

**Decision**: Parse token usage from `turn.completed.usage`; set USD cost to unknown/incomplete for Codex turns unless a future Codex event explicitly supplies a USD amount. In explicit no-dollar-ceiling mode, unknown USD cost does not stop the bounded run.

**Rationale**: The Codex JSONL event contract reports input, cached-input, output, cache-write, and reasoning token counts; it does not define a per-turn USD charge. Codex CLI is authenticated through a ChatGPT plan, whose usage limits remain in force.

**Alternatives considered**:

- Store `$0.00`: rejected because that would falsely imply the run was free.
- Estimate a dollar amount from model pricing: rejected because subscription billing is not a direct API token bill and pricing can change.
- Continue unknown-cost turns only when the explicit flag is passed: selected to make the unbounded mode deliberate and auditable.

## Decision 3: Disable non-simulation tools, memory, and session persistence

**Decision**: Use Codex CLI feature switches to disable direct shell/execution, apps/plugins, browser/web search, and image tools; leave the Code Mode host available only as the model-required MCP orchestrator; configure only the local simulator MCP allowlist; use `--ephemeral`, disable Codex memories, and launch from a temporary directory outside the repository so project instructions and repository files are not implicitly available.

**Rationale**: Preserve the existing blind evaluation boundary, which disables Claude built-ins and all non-simulation MCPs. The installed GPT-6 Luna CLI required the Code Mode host to invoke MCP, but a smoke run succeeded with direct shell and other built-ins disabled and emitted only an allowed `trade_republic` MCP call. OpenAI's Codex configuration supports model instructions files, MCP tool allowlists, and disabling feature flags; CLI JSONL provides MCP-call items and token usage.

**Write approval finding**: The first 13-review Codex run completed but every `tr_record_decision` call and its one `tr_request_order` call were marked failed. Source inspection showed the runner configured `default_tools_approval_mode = "auto"` together with non-interactive `approval_policy = "never"`; Codex's `auto` mode requires approval for non-read-only and destructive/open-world MCP tools. Keep the server default at `auto` and set `approval_mode = "approve"` only for `tr_record_decision`, `tr_request_order`, and `tr_request_cancel_order` on the single local scenario-backed server. This lets the agent write only to the simulation journal/order log while no live server or broker credentials are configured. The failed-write diagnostic remains preserved at `~/.tradingagents/simulation-runs/gpt-6-luna-high-2024-2026`; it is excluded from the strategy comparison.

**Completed run**: `gpt-6-luna-high-2024-2026-write-enabled` completed 13/13 reviews with the scoped approval settings. It ended at €10,008.33 (+0.0833%) with three filled orders and a 5.5806% maximum drawdown; the equal-weight SAP/ASML benchmark returned +29.4479%. Of 227 MCP calls, 224 completed and three `tr_record_decision` calls failed; order preview/request calls succeeded. Token totals were 3,332,731 input (2,810,880 cached), 50,743 output, and 17,172 reasoning. USD cost and exact provider model revision were unavailable. The report and trace are under `~/.tradingagents/simulation-runs/gpt-6-luna-high-2024-2026-write-enabled`.

**References**:

- [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference): MCP server commands/allowlists, feature flags, model instructions, memory controls, and sandbox settings.
- [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode): `codex exec --json` JSONL event format and token usage.
- [OpenAI reasoning models](https://developers.openai.com/api/docs/guides/reasoning): model effort controls and GPT-6 Luna context; high effort may increase reasoning work and latency.
- [Codex CLI event types](https://github.com/openai/codex/blob/main/sdk/typescript/src/events.ts) and [Codex MCP item shape](https://raw.githubusercontent.com/openai/codex/main/sdk/typescript/src/items.ts).
- [Codex MCP approval modes](https://learn.chatgpt.com/docs/config-file/config-reference): `auto` prompts for non-read-only tools; `approve` suppresses prompts and is scoped here to the local simulator.

## Verification completed

- The installed CLI completed all 13 reviews using `gpt-6-luna` at high effort, with only the local scenario-backed `trade_republic` MCP configured. The runner's JSONL parser rejects unexpected non-MCP item types.
- Corrected-run trace: 227 allowed MCP calls, 224 completed and three failed; all failed calls were decision-journal writes. No order preview/request call failed. All three requested orders filled in the local replay.
- Focused simulation tests: 36 passed. Ruff, Import Linter, and `project-composition-check tai` passed.
- Full project suite: 2,469 passed, 2 skipped, and 50 failed in unrelated live/post-fill tests that expect a fixed historical execution date of 2026-10-01 while the environment date is 2026-12-09. No live execution modules were changed.

## JSONL metadata regression (2026-12-09)

A later 41-review run stopped at 2023-05-17 with `Codex emitted an unexpected tool event`. The parser accepted only `agent_message` and `mcp_tool_call` items, then raised without preserving the unsupported item type. The original process had already discarded its captured JSONL stream, so the exact item type cannot be recovered. The official [Codex thread item definition](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs#L1008-L1058) includes `reasoning` and `todo_list` as non-action metadata as well as command, file-change, web-search, collab, error, and MCP items. The runner now ignores reasoning and todo metadata without persisting their contents, continues to fail closed on unsupported/action item types, and includes only a sanitized item type in that error. A one-review diagnostic on the failing date completed 19 MCP calls with no failures, but did not reproduce the original event. The full replay must confirm this parser repair.

- Regression tests: 30 Codex-runner and evaluator tests passed after the parser change.
- The first replay after the JSONL parser fix completed 41/41 reviews, but its audit found ten failed MCP calls: eight journal summaries exceeded the 2,000-character contract, one journal input contained an undeclared extra summary field, and one order preview supplied a fractional quantity despite the whole-unit-only schema. It is diagnostic-only and cannot establish clean tool reliability. Spec 041 raised the journal bound to 4,000, tells the agent to use only declared fields, and exposes the positive-integer quantity rule in both order schemas and the evaluation prompt.
- A second 41-review replay completed with 1,013 MCP calls and three failed journal writes: one empty evidence fingerprint, one empty thesis summary, and one undeclared `thesis_summary2`. Its order path completed without failures, but the run remains diagnostic-only. The evaluation prompt now requires a non-empty summary and evidence fingerprints copied from tool results; the input model joins numeric thesis continuation fields under the existing 4,000-character cap while rejecting other extras. A fresh 41-review replay is pending these final changes.

## Web-search isolation failure and repair (2026-12-09)

The next full replay stopped on review 10 (2023-06-26) because Codex emitted a `web_search` JSONL item that the runner correctly rejected as an unsupported non-MCP action. The runner already set `tools.web_search = false`, but that feature flag did not remove the top-level Codex web-search tool: the Codex configuration's `web_search` mode defaults to `cached`, so the model could still emit a search event. Since historical replay must not gain information published after the simulated date, that attempt is invalid and has no accepted performance report.

The runner now sets the top-level `web_search = "disabled"` mode as well as disabling the feature flag, and the evaluation prompt explicitly forbids external browsing and instructs the model to mark missing dated news as unknown. Regression tests assert both the runner configuration and the prompt constraint. A one-review diagnostic on the failing date completed 23 local Trade Republic MCP calls with no failed calls, emitted no rejected web-search event, and completed within the evaluator's no-network boundary; its unfilled order was canceled when the one-date replay ended. The restarted 41-review replay passed the previously failing 2023-06-26 review and completed all 41 reviews.

The configuration distinction is documented in the [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference), which defines `web_search` as a top-level mode (`cached`, `indexed`, `live`, or `disabled`) and says `disabled` removes the tool. Codex JSONL represents an actual search as a `web_search` item ([event definition](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs#L1042-L1046)).

## Accepted broad current-favorites replay (2026-12-09)

Run `gpt-6-luna-high-current-cash-favorites-no-web-20261209` completed 41/41 reviews over the 2022-07-01–2026-12-08 window using 18 current favorites and the private current-cash snapshot. All 1,142 Trade Republic MCP calls completed, all 41 structured decision records passed validation, and no non-allowlisted tools or live/network boundaries were used. Seven simulated orders were submitted: six filled and one was canceled at the replay boundary. `fills.csv` agrees with the report's six fills, and the final `portfolio.csv` equity and positions reconcile with `report.json`.

The agent returned +19.6125%, with a 9.0055% maximum drawdown and €6.99 in modeled fees. The equal-weight buy-and-hold benchmark returned +245.9608%; the agent therefore lagged it by 226.3483 percentage points. Codex used 11,573,564 input, 190,087 output, and 59,541 reasoning tokens; its USD charge remains unknown. The experiment is exploratory: it replays today's favorites backward, starts with cash rather than historical holdings, has no point-in-time news/filing/fundamental/macro fixtures, and uses the configured simplified fill/cost model. The report is stored outside the repository at `~/.tradingagents/simulation-runs/gpt-6-luna-high-current-cash-favorites-no-web-20261209/report.json`.

## Final verification

- Project offline test gate: 2,533 passed, 1 skipped (optional Bedrock dependency), 1 deselected integration test, 20 warnings, and 116 subtests passed.
- Import Linter: four dependency contracts kept, none broken. Ruff: passed.
- The explicit parent composition gate also passed, including 24 outer-repository contract tests. Its local launcher template was corrected to dispatch `.ai/composition/check.sh` and propagate its exit status; that launcher file is outside the TradingAgents repository and is not included in the repository commit.
- Graphify code refresh: 7,707 nodes, 21,590 links, and 269 communities. It re-extracted four AST files and retained 725 nodes from 86 files absent from the current scan corpus under its fail-closed policy. Generated graph output is excluded from the commit.
