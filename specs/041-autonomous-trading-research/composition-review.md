# Composition review: Autonomous Trade Republic research

## Scope

This review covers the shared Trade Republic MCP contract, live and blind service adapters, Codex/Claude evaluation runners, evaluator-owned chronology and fills, structured decision memory, and CLI/report outputs. It checks that provider/runtime choices do not change trading authority, account state, or the simulation boundary.

## Composed paths and invariants

- The Codex and Claude runners read the same model-agnostic Trade Republic operator instructions and expose the same 16 shared MCP tools. The Codex runner disables direct shell, browser/search, apps/plugins, memory, and session persistence; its only enabled MCP server is the local scenario-backed simulator. It removes broker credentials from the child environment.
- The live and blind servers register the same MCP factory and schemas. `tr_search.asset_type` is restricted to the values accepted by the service; the description and operator instructions direct ETF searches to `fund`. `tr_record_decision` validates bounded structured records in the shared model, with the 4,000-character thesis limit exposed in the schema and tool description. The evaluator prompt requires only declared input fields. Preview and request orders require positive whole-unit quantities.
- Blind research responses redact internal fixture names and fixture-specific wording while preserving real provider attribution and explicit coverage gaps. Blind deferred orders return a neutral acceptance result; only transparent local simulation describes the evaluator's next-candle scheduling.
- The evaluator owns the as-of timestamp, portfolio state, next-eligible-candle fills, fees/slippage, benchmark, and report. Agents cannot read evaluator time, mutate live brokerage state, or settle an order against the decision candle.
- USD-cost ceilings are optional for one-run Codex evaluations where provider cost is not observable. Token counts are retained, unknown cost is not reported as zero, and scenario-matrix aggregate budgets remain finite.

## Verification

- Full suite: **2,533 passed, 1 skipped, 1 deselected integration test, 20 warnings, 116 subtests passed**. The skip is the optional Bedrock dependency.
- Focused MCP contract tests and the richer decision-record validation tests passed.
- `uv run ruff check .`: passed.
- `uv run --extra dev lint-imports`: **4 contracts kept, 0 broken**, including simulation isolation from live execution and network providers.
- `project-composition-check tai`: passed after fixing the local launcher template to dispatch the explicit repository gate and propagate its exit status. The parent gate ran 24 outer-repository tests, all passing; the launcher template is outside the TradingAgents repository and is not in the commit.
- `graphify update .`: refreshed to 7,707 nodes, 21,590 links, and 269 communities; four AST files were re-extracted. Graphify retained 725 nodes from 86 files that left its scan corpus under its fail-closed policy. The graph is untracked generated output and is not part of the commit.
- The accepted broad replay completed 41/41 reviews with 1,142/1,142 MCP calls successful and 41 decision records satisfying the shared schema. Seven local orders were submitted, six filled, and one canceled; the fills and final portfolio ledger reconcile with the report. The agent returned +19.6125% with 9.0055% drawdown, while equal-weight buy-and-hold returned +245.9608%, a 226.3483 percentage-point lead over the agent. No live broker, live credentials, or network access were used.

## Residual risks

- The selected scenario contains 18 of 21 favorites. Three favorites lack usable public historical pricing or duplicate another exposure, so this run is not exhaustive across the saved watchlist.
- The Trade Republic order path accepts whole instrument units only. Fractional share/ETF/crypto orders are not represented, so low starting cash and high-priced favorites can leave uninvested cash even when the agent wants a smaller position.
- Historical news/filing fixtures are not available for this scenario. The chronological evaluation therefore cannot claim point-in-time news research; web search stays disabled to avoid future-information leakage.
- The run is a counterfactual that starts with the account's captured cash and replays historical market data. It is not the account's actual historical trading record or a forecast of future returns.
- Public adjusted historical prices can differ from Trade Republic execution prices. Taxes, dividends/corporate actions, internal FX conversion, and endogenous market impact are not fully represented.
- Live order behavior, session expiry, and repeatable market edge remain unverified. Simulation success does not authorize or imply a live order.

## Verdict

**PASS WITH RISKS.** The shared contracts, full project gate, no-web 41-review replay, and order/fill reconciliation pass. The agent gained over cash but materially underperformed the passive benchmark; current-favorite look-ahead, absent historical research fixtures, and simplified execution costs remain limitations.
