# Data Model: Codex Historical Simulation Runner

## Agent turn

- `timestamp`: evaluator-owned historical timestamp.
- `model`: selected alias, expected `gpt-6-luna`.
- `effort`: selected Codex reasoning effort, expected `high`.
- `response`: final natural-language answer, if supplied.
- `tool_calls`: allowed Trade Republic MCP tool names and arguments, with result hashes/lengths rather than full tool output.
- `duration_seconds`: elapsed CLI time.
- `usage`: optional non-negative token counts from Codex JSONL.
- `cost_usd`: unknown unless explicitly supplied by provider.
- `cost_reported`: whether USD cost is available for this turn.
- `status`: completed or runner error.

## Evaluation usage summary

- `model_budget_usd`: `null` when the explicit no-dollar-ceiling mode is selected.
- `model_cost_usd`: `null` when cost is incomplete; never coerce unknown cost to zero.
- `model_cost_reported_partial_usd`: sum of known costs, if any.
- `model_cost_complete`: true only when every attempted turn reports USD cost.
- `model_usage_tokens`: per-category token totals and completeness.
- `agent_execution`: planned/completed reviews, stop reason, and historical replay completion.

Codex mode is single-evaluation only in this feature; matrix runs continue to require a finite aggregate dollar budget.
