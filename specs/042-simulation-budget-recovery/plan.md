# Implementation Plan: Simulation Budget Exhaustion Recovery

## Summary

Handle the Claude CLI's structured budget-exhaustion stream event as a bounded stop rather than an opaque subprocess failure. Add a preflight reserve, preserve simulated tool side effects and cost data from the incomplete turn, finish the local replay, and mark the report with its stop reason.

## Boundaries

1. **Claude runner** (`tradingagents/evaluation/claude_code_runner.py`): parse stream result metadata before checking the process exit code. Convert only `error_max_budget_usd` into a structured incomplete turn; continue sanitizing stderr.
2. **Evaluator** (`tradingagents/evaluation/traderepublic_agent_evaluator.py`): stop future model turns on the configured reserve or structured budget error, account for known cost, validate any order log from that turn, continue candle/fill replay, and write explicit run-completion metadata.
3. **CLI** (`cli/simulation_commands.py`): accept/report the per-turn reserve and tell the operator when an evaluation stopped early for budget.
4. **Scenario matrix** (`tradingagents/evaluation/scenario_matrix.py`): preserve its aggregate-cost invariant when a turn's reported cost is missing; a known-cost budget stop remains an explicitly labeled run outcome.

## Data and State Decisions

- Keep the existing top-level report status for compatibility and add `agent_execution` with planned reviews, successful reviews, stop reason, and whether the historical replay reached its end.
- Add `status` to decision-trace entries. Existing successful entries are `completed`; a CLI budget failure is `budget_exhausted` and does not count as a successful decision.
- Include a cost from an incomplete turn only when the CLI reports it. Missing cost sets `model_cost_complete` false.
- Continue using the order log as the source of accepted simulator orders. Read it after both successful and structured budget-exhausted turns.
- Keep current strict behavior for all other subprocess errors. Never print raw CLI stderr into user-facing errors or artifacts.
- Default the minimum per-turn reserve to $0.25 based on the observed successful Sonnet turns ($0.135-$0.203 in the latest pilot); expose an override and record it in the report. This reserve is a heuristic, not a provider-cost guarantee.

## Validation

- Runner contract test: non-zero exit plus structured budget subtype returns a typed incomplete result and retains cost/tool metadata; unrelated failures remain errors.
- Evaluator composition test: an incomplete budget turn that writes an order preserves it, fills it on a later candle, counts only completed decisions, records actual spend, and blocks further calls.
- Preflight test: remaining budget below reserve prevents the next runner call and still writes the report.
- CLI test: reports an early budget stop clearly.
- Run focused simulation tests, full applicable tests, project composition check, and composition review.

## Risks

- The Claude CLI may report usage above the requested turn ceiling. The evaluator cannot retroactively prevent that charge; it must account for the reported amount and stop further calls.
- A missing cost on an incomplete turn prevents reliable aggregate budget accounting, so matrix execution must stop after that run.
- The reserve may be insufficient for unusually large research turns; structured recovery remains the fallback.
