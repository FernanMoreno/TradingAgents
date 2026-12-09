# MCP Contract: Research-Driven Trading

## Shared tools

The live and blind simulation MCP servers expose the same tool names and input schemas. Tool responses identify sources, date coverage, and freshness without exposing session or account credentials.

### Instrument research

Input: ISIN, exchange (optional), bounded history range, bounded news lookback, and item limits.<br>
Output: resolved identity, price history/indicators, company news, query news, available company context, and explicit coverage gaps.

### Candidate search

`tr_search.asset_type` accepts `stock`, `fund`, `derivative`, `crypto`, or `bond`. Trade Republic ETFs are queried with `fund`; unsupported aliases such as `etf` are excluded from the input schema.

### News search

Input: text query, optional resolved instrument identity, `from`/`to` dates, and a maximum result count.<br>
Output: title, publisher, publication time, retrieval time, URL, bounded summary, query, and provider. Future or out-of-window results are excluded or marked invalid.

### Company context

Input: resolved instrument identity and optional filing period.<br>
Output: source-tagged facts/filings, observation/publication dates, vintage status, and explicit unavailable fields. Current-only facts are marked ineligible for historical steps.

### Candidate research brief

Tool: `tr_research_bundle` (read-only, same name and input schema in live and blind servers).

Input: exact ISIN/listing, bounded price-history range, requested supported calculations, bounded company/market news window, and optional company-context window.

Output: current account and favorites context plus one validated `ResearchBundle` with the resolved instrument identity, quote, requested history and calculations, source-labelled news/company context, retrieval/observation/publication timestamps, deterministic fingerprint, and explicit missing/stale/unsupported coverage. Account credentials and session identifiers are excluded. A provider failure is returned as a coverage gap; it is not interpreted as no event.

### Decision context and journal

- `tr_decision_context` returns the current account snapshot, active non-secret risk mandate, candidate briefs, and a bounded set of relevant prior `DecisionMemoryRecord` values.
- `tr_record_decision` accepts one bounded structured record after a decision. It cannot change order authority, account settings, risk limits, or broker state.
- The record input includes instrument references, action, a concise thesis (maximum 4,000 characters), up to ten invalidation conditions (maximum 300 characters each), dated evidence references, order references, and a known outcome. The tool schema, description, and operator instructions expose these bounds and instruct agents to send only declared fields. The service supplies decision/creation timestamps and source fingerprint. Order tools require positive integer instrument units and describe that fractional quantities are unsupported.
- The live journal is scoped to the authenticated account. The blind journal is scoped to one scenario run and only returns records available at its evaluator timestamp.
- Results include the selected prior record IDs and context-budget status. Full previous assistant responses are not returned as memory.

### Historical evaluation

Evaluation time advancement belongs to the runner, not an agent-callable MCP tool. At each step, the server exposes only data available through the current timestamp. The blind tool description does not mention simulation.

### Order status and cancellation request

- `tr_orders` remains a read-only status query.
- `tr_request_cancel_order` accepts an exact order ID. It refreshes broker state and verifies that the identified order is a cancellable simple order before creating an action request.
- A live request is recorded for owner approval and never dispatches from MCP, including when automatic order entry is enabled. The CLI approve command is the explicit owner action; a pending, denied, or unresolved cancellation freezes replacement orders on that ISIN.
- After owner approval, service dispatch rechecks account identity and order status, persists `cancel_pending` before the single cancel call, and reconciles by exact broker order ID. A timeout becomes `unknown`/`cancel_pending`; it never triggers a blind retry. The CLI status command only reads and reconciles state.
- A replacement is not one atomic tool call: the order must be confirmed canceled, or observed in another terminal broker state, before the service permits a new request on that instrument.
- In blind mode, cancellation is applied only to the local simulated order book, preserves any partial fill, and affects only later fills.

## Execution separation

- Research tools are read-only; they may use the broker's authenticated read adapter for the requested account and favorites context, but they cannot expose session credentials or approve, submit, or cancel orders.
- Decision-journal writes record agent assertions only; they cannot modify live execution state or policy.
- The blind server is constructed only from scenario-local files and simulated state.
- Simulated order tools use configured gates and fill assumptions and never invoke the live broker.
- Live order dispatch remains subject to existing account authorization, freshness, limits, approval, kill-switch, and unknown-outcome recovery. Live cancellation requires the staged owner approval and matching account scope.
- Automatic live dispatch additionally requires explicit opt-in in the account policy. A tool argument or agent-authored memory cannot enable it.

## Failure behavior

- Provider failures return a sanitized provider/status code and coverage gap, not raw response bodies or credentials.
- Missing source timestamps are marked unknown; they are not inferred from fetch time.
- Invalid or future-dated results do not enter a historical decision bundle.
- If all material sources are unavailable or stale, the agent must report insufficient evidence and hold.
