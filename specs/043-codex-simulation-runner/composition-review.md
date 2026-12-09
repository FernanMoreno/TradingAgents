# Composition Review Report: Codex Historical Simulation Runner

## Changed subsystems

- Codex CLI runner configuration, JSONL parsing, tool approvals, and provider token accounting.
- Trade Republic evaluator, report metrics, CLI model selection, budget controls, and scenario-matrix boundary.
- Shared live/blind MCP schemas, simulator research responses, order/decision journal validation, and operator instructions.
- Simulation specifications, test coverage, and user-facing run documentation.

## Neighboring subsystems reviewed

- Claude runner and its finite USD-cost behavior.
- Live Trade Republic service, shared MCP factory, order authorization, and account store.
- Blind simulator service, scenario research fixtures, evaluator-owned clock/state, deferred fills, and cancellation at replay end.
- Scenario matrix and aggregate finite budget; Codex no-cost-limit mode remains rejected there.
- CLI/report output, decision journal, portfolio ledger, fills, and baseline calculation.

## Contracts and invariants checked

- Codex receives only the allowlisted local `trade_republic` simulator through Code Mode. Direct shell, browser/search, external MCPs, live credentials, memories, and session persistence are disabled. The top-level Codex `web_search` mode is explicitly `disabled`; the lower-level feature flag alone was insufficient.
- Noninteractive approval is scoped to the simulator's three state-writing tools. Read tools remain in `auto`; no live service or broker credentials are configured.
- Historical timestamps, portfolio state, next-candle fills, costs, and reporting remain evaluator-owned. The runner reports unknown USD cost as unknown and records token counts separately.
- Shared decision records require a non-empty bounded thesis summary and valid structured evidence references. Order quantities are positive whole units. Matrix-level cost limits remain finite.
- The run trace contained 41/41 completed reviews and 1,142/1,142 successful allowlisted MCP calls. All 41 decision records were present and passed summary/evidence/field validation. Seven orders were submitted, six filled, and one canceled; the six fill rows reconcile with the report. The final portfolio ledger reconciles with report equity and positions.
- The report states that live brokerage, live credentials, and network access were not used.

## Architecture and composition checks

- Project offline test gate: **2,533 passed, 1 skipped**, 1 integration test deselected, 20 warnings, and 116 subtests passed. The skip is the optional Bedrock dependency.
- Import Linter: **4 contracts kept, 0 broken**, including simulation isolation from live execution and network paths.
- Ruff: passed.
- Explicit parent composition gate: **24 tests passed** after fixing the local launcher template to run `.ai/composition/check.sh` and return its exit status. That global template is outside the TradingAgents repository and is not included in the repository commit.
- Graphify code refresh: 7,707 nodes, 21,590 links, and 269 communities. Four AST files were re-extracted. The graph retained 725 nodes from 86 files absent from the current scan corpus under its fail-closed policy; generated output is excluded from the commit.
- The automated Spec Kit analyzer was unavailable because this checkout lacks `.specify/scripts/bash/check-prerequisites.sh`; spec, plan, task, and contract consistency was reviewed manually.

## Composition scenarios run

- A one-review diagnostic on the former failure date (2023-06-26) completed 23 local MCP calls with no failures and no rejected web-search event. Its unfilled order was canceled at the replay boundary.
- The broad replay `gpt-6-luna-high-current-cash-favorites-no-web-20261209` completed all 41 reviews. It returned **+19.6125%**, while equal-weight buy-and-hold returned **+245.9608%**; maximum drawdown was **9.0055%**, modeled fees were €6.99, and model USD cost was unavailable. The agent gained over cash but lagged the passive benchmark by **226.3483 percentage points**.
- Fake JSONL, runner, evaluator, MCP, and matrix tests cover unsupported events, tool allowlisting, token usage, malformed records, order quantity validation, budget stops, and no-cost-limit isolation. A separate Pact deployment contract was not applicable: the simulator MCP provider and CLI consumer are launched as one local process tree.

## Failures and root causes

- Initial local writes failed because Codex's noninteractive `approval_policy = "never"` conflicted with the MCP default `default_tools_approval_mode = "auto"`. Approval is now narrowly scoped to the local simulator's state-writing tools.
- The JSONL parser initially rejected non-action `reasoning` and `todo_list` metadata. It now discards those contents while keeping fail-closed behavior for unsupported actions.
- Full model turns exposed schema mismatches: oversized journal summaries, an undeclared continuation field, fractional units, and empty summary/evidence values. The shared input model and prompt now define the same 4,000-character/whole-unit/field/evidence contract; the final run recorded no MCP failures.
- `tools.web_search = false` did not remove Codex's top-level search tool, which defaults to cached search. The prior replay stopped at review 10 on a `web_search` item. Setting `web_search = "disabled"` at the top level removed the tool; the corrected run passed that review and completed 41/41.
- The installed composition-check launcher initially returned PASS without running the repository's explicit gate. The local canonical launcher template was corrected, and its contract test plus all 24 outer tests passed. This change is environment-level and not part of this repository's commit.

## Residual risks

- The replay applies today's 18-favorite universe and a current cash snapshot backward over 2022–2026. It starts without historical positions and is subject to look-ahead universe bias.
- No point-in-time news, filings, company fundamentals, or macro fixtures were available. External web research was deliberately disabled to avoid future-information leakage.
- Adjusted public candles and the simplified fill/cost model do not reproduce Trade Republic spreads, queue priority, tax, all corporate actions, currency effects, or endogenous market impact.
- Codex did not report a USD charge or exact deployed model revision. ChatGPT plan quotas and provider availability still apply despite no evaluator-side dollar ceiling.
- No live order path, authenticated live session expiry, or repeatable market edge was tested. The simulation result is exploratory and does not predict future returns.

## Final verdict

**PASS WITH RISKS.** The 41-review run completed with clean MCP calls and reconciled simulated orders/fills. The agent's positive return materially lagged the passive benchmark, and the scenario's look-ahead universe and missing point-in-time research prevent a profitability claim.
