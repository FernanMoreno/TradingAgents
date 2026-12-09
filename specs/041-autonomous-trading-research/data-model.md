# Data Model: Research-Driven Trade Republic Trading Agent

## ResearchItem

- `instrument_isin`: Stable instrument identity when the item is instrument-specific.
- `exchange_id`: Listing identifier when available.
- `provider`: Data provider name.
- `source_name`: Publisher, filing authority, or dataset label.
- `source_url`: Direct source link when available.
- `retrieved_at`: Time the agent service fetched the item.
- `observed_at`: Time the provider says the price/fact was observed.
- `published_at`: Publication time for news or filing.
- `valid_from` / `valid_to`: Source validity window when supplied.
- `requested_from` / `requested_to`: Requested coverage window.
- `kind`: `price_history`, `news`, `fundamental`, `filing`, `calendar`, or `coverage_gap`.
- `content`: Bounded structured payload; article content remains inert text.
- `vintage`: `point_in_time`, `current_snapshot`, or `unknown`.
- `status`: `available`, `partial`, `stale`, or `unavailable`.

## ResearchBundle

- `instrument`: ISIN, exchange, ticker, currency, and source symbols.
- `decision_time`: Timestamp at which the agent must decide.
- `quote`: Fresh Trade Republic quote and observation time for live actions.
- `history`: Bars no later than `decision_time`, with source and adjustment basis.
- `indicators`: Calculations over the included history and their input window.
- `news`: Dated company and market/sector research items.
- `company_context`: Fundamentals and filings with vintage and retrieval metadata.
- `coverage_gaps`: Providers, date windows, or fields not available.
- `fingerprint`: Deterministic identity for the inputs used in the decision.

## TradingThesis

- `candidate`: Resolved instrument identity.
- `direction`: `buy`, `sell`, or `hold`.
- `horizon`: User mandate window.
- `evidence_for`: Dated source references supporting the thesis.
- `evidence_against`: Dated source references challenging the thesis.
- `catalysts`: Upcoming or recent events with dates and source links.
- `invalidation`: Observable conditions that would invalidate the thesis.
- `risk_budget`: Applicable configured exposure and loss constraints.
- `size_rationale`: Quantity calculation and input assumptions.
- `decision_reason`: `signal`, `risk_limit`, `stale_data`, `insufficient_evidence`, or `no_candidate`.

## EvaluationStep

- `decision_time`: Current evaluator-owned timestamp.
- `available_data_fingerprint`: Snapshot of all permitted inputs at the step.
- `decision`: Thesis/action and tool-call record.
- `orders` / `fills`: Simulated requests, status, execution price, fees, and slippage.
- `portfolio`: Cash, positions, equity, exposure, and P/L after the step.
- `benchmark`: Benchmark value at the same timestamp.

## EvaluationReport

- Scenario/data fingerprint and time range.
- Agent/model configuration and number of decision steps.
- Ending cash, positions, net return, fees, turnover, max drawdown, and exposure.
- Benchmark return and cash-only baseline.
- Missing-data, point-in-time, corporate-action, currency, and fill assumptions.
- Orders rejected by the risk gate and decisions that held cash.
- Price interval, periods-per-year convention, currency, adjustment basis, and modeled/unmodeled costs.
- Exact model version when supplied by the provider; otherwise the returned alias and an explicit unknown revision.

## DecisionMemoryRecord

- `decision_id`: Stable ID scoped to the live account or simulation run.
- `as_of`: Decision timestamp; historical readers exclude later records.
- `instruments`: Resolved ISIN/exchange references considered or selected.
- `action`: `buy`, `sell`, `hold`, or `no_candidate` as proposed by the agent.
- `thesis_summary`: Bounded summary of rationale, horizon, catalyst, and invalidation conditions (maximum 4,000 characters).
- `invalidation_conditions`: Up to ten bounded, observable conditions that would invalidate the thesis.
- `evidence_refs`: Source URLs or immutable research fingerprints with publication/observation time; no full article body.
- `order_refs`: Exact order IDs and their last broker/evaluator-observed status.
- `outcome`: `pending`, `filled`, `partially_filled`, `expired`, `canceled`, `rejected`, or `unknown` when applicable.
- `created_at`: Record creation time, separately from market decision time.
- `source_fingerprint`: Identity of the account/research context from which the record was created.

## DecisionContext

- `account_snapshot`: Current cash, positions, currency, open orders, and observation time from broker or evaluator state.
- `risk_mandate`: Active permitted universe, capital/exposure bounds, loss limits, approval mode, and kill-switch state.
- `candidate_briefs`: Bounded `ResearchBundle` records for the selected candidates.
- `prior_records`: Relevant `DecisionMemoryRecord` values with `as_of <= decision_time`.
- `context_budget`: Server/evaluator-owned maximum serialized size and record count, plus the selection reason for each included prior record. The agent cannot increase these limits.
- `decision_time`: Live snapshot time or evaluator-owned historical time.

## OrderActionRequest

- `action_id`: Stable idempotency key for one requested order action.
- `order_id`: Exact Trade Republic order identity.
- `requested_action`: `cancel`; replacement is represented as cancel plus a new order intent after confirmed cancellation.
- `observed_status`: Broker status and observation time at request creation.
- `approval_state`: `pending_approval`, `approved`, `rejected`, `dispatched`, `unknown`, or `completed`.
- `result_status`: Reconciled broker order state after one status check.
- `policy_fingerprint`: Account policy that authorized or deferred the request.

## ScenarioMatrix

- `matrix_id`: Stable run-matrix identifier.
- `runs`: Independent scenario references with development/holdout role, date window, universe, and data fingerprint.
- `model_config`: Shared model/effort and per-run settings.
- `total_budget`: Aggregate model-call cost ceiling across all runs.
- `comparison_report`: Per-run outcomes and comparability status, including currency, benchmark, interval, and price basis.

## Invariants

- Research item timestamps never move forward during historical replay.
- Current-only fundamentals are not eligible in historical evaluation.
- Research content cannot change instrument identity or configured risk policy.
- Simulation state and data are local to the scenario and cannot instantiate the live broker.
- An empty research response is not represented as a zero, neutral signal, or evidence of no event.
- Full prompts/responses may remain in private audit artifacts but never substitute for bounded structured decision history.
- Live decision records and scenario records are isolated; historical context is restricted to records available at its decision time.
- Automatic live actions require the explicit account policy and all existing live authorization and risk gates.
- Order replacement cannot proceed while cancellation is pending or uncertain.
- Annualized risk metrics are not reported when interval, currency basis, or sample requirements are unsupported.
