# Data Model: Evaluation Performance

## ResearchBundle

- `history`: full OHLCV rows when requested; empty when `history_included` is false.
- `history_included`: explicit truth value for whether raw OHLCV rows were returned.
- Existing `indicators.requested_range`, `indicators.first_timestamp`, and `indicators.candle_count` describe the calculation series in both compact and full modes.
- `portfolio_context_included`: explicit truth value for whether account and favorites context is present in the outer response.
- `account_context` and `favorites_context`: current shapes retained; when omitted by request they are `{}` and `[]` and the marker is false.
- `fingerprint`: hashes the returned evidence representation, so compact and full representations can differ without hiding omitted fields.

## Runner Progress / Timing

- `review_index`, `review_count`, and historical timestamp identify an evaluation step.
- `event_type` is a fixed safe value such as `review_started`, `tool_completed`, or `review_completed`.
- `tool_name` is limited to the configured allowlist.
- `duration_seconds` is monotonic elapsed time. Per-tool timing is included only when a reliable start and completion boundary is observed.
- `result_characters` and `result_sha256` remain; raw result payloads and stderr details are never included in the decision trace.
