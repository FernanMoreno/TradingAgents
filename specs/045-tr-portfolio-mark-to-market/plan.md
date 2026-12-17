# Implementation Plan: Trade Republic Portfolio Mark-to-Market

**Spec**: `specs/045-tr-portfolio-mark-to-market/spec.md`

## Design

Add exact listing currency to the resolved instrument identity without changing its instrument-wide currency. Attach that listing currency to fresh quotes. When the categorized portfolio omits current value, mark supported unit-priced holdings from `quantity × last`, and record quote source and time. Keep currencyless average cost unknown. Compute equity only from complete, same-currency values and identify quote-derived equity as estimated.

## Boundaries

| Subsystem | Change | Boundary |
|---|---|---|
| `traderepublic/provider.py` | Resolve exact listing currency and enrich missing supported position values | Uses existing read-only instrument and ticker calls; stale/missing data stays unknown |
| `traderepublic/models.py` | Expose listing currency, quote currency, value provenance, quote time, and estimated equity | Additive optional fields preserve existing consumers |
| `execution/models.py` | Mark quote-derived broker position values and estimated equity | Additive metadata; risk-increasing orders still require non-estimated account evidence |
| `execution/risk.py` | Keep quote-enriched values informational for portfolio analysis | Estimates cannot alone complete risk-increasing order checks |
| `traderepublic/broker.py` | Propagate estimation markers with position values | No order or persistence side effects |
| Tests | Cover actual categorized payload, exact listing match, stale/missing quote, cost-basis ambiguity, broker propagation, MCP schema | Live test remains read-only |

## Risks and Mitigations

- An instrument can list in several currencies. Resolve currency by the selected exchange's exact listing record; never use the instrument-wide fallback for a quote mark.
- The broker may omit or stale the last quote. Keep value and equity unknown.
- Current quote currency cannot establish historical purchase currency. Do not fill average cost from it.
- More positions require more quote reads. Reuse the broker client's existing connection and avoid parallel reads on its single-reader websocket.

## Verification

Run the new provider regression tests red then green, broker/MCP contract tests, full pytest suite, Ruff, import contracts, and `project-composition-check`. Verify the live account by matching quantities and checking each quote's freshness and listing currency; submit no orders.

## Verification results

- `uv run pytest -q`: 1,889 passed.
- `uv run ruff check .`: passed.
- `uv run lint-imports`: 4 contracts kept, 0 broken.
- `project-composition-check "$(cat .ai/project-name)"`: passed; 1,885 offline tests, 4 deselected, and 24 outer tests passed.
- Live read-only account snapshot: 4 positions, 4 fresh EUR quote marks, 4 unknown cost bases, and 0 orders. No order mutation was called.
