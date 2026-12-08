# MCP Contract: Research-Driven Trading

## Shared tools

The live and blind simulation MCP servers expose the same tool names and input schemas. Tool responses identify sources, date coverage, and freshness without exposing session or account credentials.

### Instrument research

Input: ISIN, exchange (optional), bounded history range, bounded news lookback, and item limits.<br>
Output: resolved identity, price history/indicators, company news, query news, available company context, and explicit coverage gaps.

### News search

Input: text query, optional resolved instrument identity, `from`/`to` dates, and a maximum result count.<br>
Output: title, publisher, publication time, retrieval time, URL, bounded summary, query, and provider. Future or out-of-window results are excluded or marked invalid.

### Company context

Input: resolved instrument identity and optional filing period.<br>
Output: source-tagged facts/filings, observation/publication dates, vintage status, and explicit unavailable fields. Current-only facts are marked ineligible for historical steps.

### Historical evaluation

Evaluation time advancement belongs to the runner, not an agent-callable MCP tool. At each step, the server exposes only data available through the current timestamp. The blind tool description does not mention simulation.

## Execution separation

- Research tools are read-only and cannot approve, submit, cancel, or query the live session file.
- The blind server is constructed only from scenario-local files and simulated state.
- Simulated order tools use configured gates and fill assumptions and never invoke the live broker.
- Live dispatch remains subject to existing account authorization, freshness, limits, approval, kill-switch, and unknown-outcome recovery.

## Failure behavior

- Provider failures return a sanitized provider/status code and coverage gap, not raw response bodies or credentials.
- Missing source timestamps are marked unknown; they are not inferred from fetch time.
- Invalid or future-dated results do not enter a historical decision bundle.
- If all material sources are unavailable or stale, the agent must report insufficient evidence and hold.
