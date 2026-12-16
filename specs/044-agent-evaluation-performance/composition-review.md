# System Composition Review

## Scope and evidence

Reviewed the full path from CLI → chronological evaluator → Codex/Claude runner → bounded JSONL process → shared MCP tool schema → live or simulated service → portfolio/order ledger. Source was checked against a fresh code-only Graphify extraction in `/tmp/tai-performance-graph-20261210/graphify-out/graph.json`; the pre-existing untracked repository graph was preserved.

## Contract and state

- `tr_research_bundle` exposes optional compact-history and compact-portfolio flags through the common tool registration. Both default to `true`, preserving existing callers.
- Live and simulated results expose `history_included` and `portfolio_context_included`; fingerprints cover the representation actually returned.
- Bundle indicators and optional raw history use the same validated candle selection. The live quote reuses the already resolved instrument identity.
- Evaluation timestamps, state carry-forward, later-candle fills, and report/event persistence remain evaluator-owned. Progress callbacks do not mutate simulation state or become model context.

## Failure, timeout, and resource lifecycle

- The process reader streams stdout line by line through a queue capped at four events; each event is limited to 16 MiB. Stderr is drained concurrently and discarded.
- Timeout and parser failures terminate the child process group on POSIX, including spawned MCP children that ignore SIGTERM. Public errors omit stderr and malformed payload contents.
- Runner progress is allowlisted and contains only tool name, status, count, timestamp, and elapsed time. Model text, prompts, MCP result bodies, and credentials are excluded.
- The runners still fail closed on malformed or unsupported tool events. The evaluator preserves support for custom runners that do not accept progress callbacks. Per-tool durations are provider event intervals, not a pure measurement of service CPU time.

## Architecture and integration checks

- Focused Trade Republic, evaluator, runner, and process-stream tests after the final source change: 94 passed in 16.11s.
- `project-composition-check tai`: passed after the final source change. Offline fork suite: 2,548 passed, 1 skipped (optional Bedrock dependency missing), 1 deselected, 116 subtests passed in 179.70s. Import Linter kept all four contracts; Ruff passed; outer workspace suite passed (24 tests in 1.72s).
- `uv run ruff format --check` on the new process helper and process tests: passed. The project defers whole-repository formatting adoption, so existing mixed formatting in touched legacy files was not mass-reformatted.
- Testcontainers were not added: this change does not cross a database or external infrastructure boundary. Pact was not added: the MCP consumers and service implementations are released and tested in one repository through a shared schema.

## Performance pilot

Using the same local scenario, date window, first five decision dates, model, and effort as the previous run: process wall time fell from 467.3s to 369.2s (-21.0%); serialized tool-result characters fell from 10,244,532 to 696,053 (-93.2%); research-bundle result characters fell by 95.1%; input tokens fell by 37.0%. The agent made 144 MCP calls versus 107 before because it screened the full favorites universe with compact bundles. All five reviews completed. This is a latency/context comparison only; it is not evidence of investment performance.

## Residual limitations

- Prompt guidance cannot force a model to stay under five deep candidates; tool-call telemetry can measure adherence, but no hard per-review cap was introduced because it would change evaluation behavior.
- Per-tool timing depends on the provider emitting identifiable start and completion events. Whole-turn duration remains available when those events are absent.
- No live Trade Republic call or order was made. Live-provider behavior was checked with deterministic fakes; the evaluated runtime is the local scenario MCP.
