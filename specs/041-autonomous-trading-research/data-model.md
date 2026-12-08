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

## Invariants

- Research item timestamps never move forward during historical replay.
- Current-only fundamentals are not eligible in historical evaluation.
- Research content cannot change instrument identity or configured risk policy.
- Simulation state and data are local to the scenario and cannot instantiate the live broker.
- An empty research response is not represented as a zero, neutral signal, or evidence of no event.
