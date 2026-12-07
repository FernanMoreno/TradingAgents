# Data Model: Blind Trade Republic MCP Evaluation

## Scenario instrument

Maps a local simulator symbol to the identity fields required by the existing Trade Republic tools.

- symbol: unique key in the local scenario.
- currency: same as the portfolio currency; cross-currency accounting is unsupported.
- candles: scenario-local OHLCV CSV path.
- favorite: whether it appears in the local favorites list.
- isin, exchange_id, ticker, name, asset_type, data_symbol: identity and search fields.

Identity metadata is optional for historical replay and required for MCP startup. One ISIN/exchange pair maps to exactly one scenario instrument.

## Process-local account state

Initialized from the scenario for one MCP process:

- portfolio currency and available/total cash;
- positions by local scenario symbol, with quantity and average cost;
- orders keyed by opaque order id;
- next-order sequence.

State-changing operations hold one reentrant lock through validation and updates. Read operations use a consistent snapshot. The service does not load or write the production execution database.

## Order

- request: ISIN, exchange, side, quantity, order type, optional limit price;
- status: filled, open, partially_filled, or rejected;
- filled quantity, local fill price, commission, slippage cost, and timestamp;
- transparent mode: deterministic simulation-prefixed ids;
- blind mode: opaque ids without simulation markers.

State transitions:

1. Preview is read-only and can reject without changing account state.
2. A marketable request fills at the static local quote, subject to configured volume.
3. A non-marketable limit request remains open.

The existing MCP contract has no cancellation or time-advance operation. An open limit remains open until the process resets.

## Quote and candle

- A quote uses the final candle close as last and applies half the configured spread to bid and ask.
- observed_at preserves the final local candle timestamp.
- Candle timestamps and OHLCV values are read-only and preserve their source order after validation.
- Transparent responses identify simulation. Blind responses use the ordinary agent-facing response shape; the user can audit the source CSV and its provider metadata outside the MCP response.

## Blindness boundary

The agent-facing MCP description/result is ordinary Trade Republic-shaped data. The owner-facing scenario file, launcher configuration, and local docs identify the evaluation setup. No scenario path or simulation label is exposed through blind tool results.
