# Graphify impact: Research-Driven Trade Republic Trading Agent

## Graph refresh

Graphify was refreshed from the current `main` worktree with code-only AST extraction and clustering. `graphify-out/graph.json` contains 7,624 nodes, 21,408 edges, and 273 communities. The incremental refresh re-extracted 3 changed code files and reused 378 unchanged files. It skipped 98 non-code files (88 documents and 10 images), because this run did not use an LLM extraction key; the conclusions below were checked against source and tests. The graph directly links the live cancellation request to its provider read, audit, persistent request model, and cancellation tests; it links the common live authorization gate to both the CLI and broker service; it links bounded decision records to both live and simulated services; and it links the evaluator to the CLI, scenario-matrix runner, fills, and Claude runner.

## Composed system paths

### Shared live service, MCP, and CLI

```text
Any MCP host or the project CLI
  -> shared Trade Republic service and policy/store
     -> account, favorites, instrument, quote, candles, research, decision journal
     -> preview / request order
        -> mode, account identity, freshness, configured risk and approval policy
        -> explicit live authorization for opted-in automatic orders
        -> existing final execution gate before broker mutation
     -> request cancellation
        -> exact broker order and account scope validation
        -> persisted owner-approval request
        -> CLI approval and one status-first dispatch
        -> reconciliation by the exact broker order id
```

The shared MCP factory defines 16 `tr_*` tools and receives a service adapter. The live server and local simulator use that same factory and input schemas. The CLI calls the same service and policy code. Account state, risk limits, authorization, approval, decision history, and order lifecycle therefore do not depend on Claude memory or a Claude prompt. Codex, Claude, OpenCode, and other MCP clients can connect to the shared server when their host is configured; the project CLI is another client-independent entry point.

### Blind chronological simulation

```text
`tradingagents sim evaluate-agent` / scenario matrix
  -> load validated local scenario and evaluator-owned as-of clock
  -> isolated agent runner with only the blind Trade Republic MCP server
     -> same 16 tool names and input schemas
        -> SimulatedTradeRepublicService with local account and research fixtures
  -> evaluator settles staged orders on a later eligible candle
  -> frequency-aware metrics, benchmark, provenance, traces, and report
```

The current chronological subprocess runner is Claude Code because the measured pilot used Sonnet at medium effort. That runner is an adapter at the evaluation boundary, not the owner of the MCP contract, trading policy, decision journal, or account state. The blind service uses the same service-facing tool contract without a live broker, session credential, network research fetch, evaluator clock tool, or simulation label in agent responses. It persists only evaluator-owned simulation state and the structured run journal between steps; Claude's automatic memory/session persistence is disabled for this runner.

## Cross-boundary invariants reviewed

- **Instrument and research identity:** account favorites and search results resolve to stable instrument/listing identities before price and research data are combined. Research responses retain provider, source URL, retrieval/observation/publication times, requested range, provenance, and explicit coverage gaps. Current-only or undated company context is excluded from historical evidence. Provider text is bounded and treated as untrusted evidence.
- **Decision context:** live journals are scoped to the account; blind journals to the scenario/run. Records are structured, bounded, and selected as of the current decision time. They contain references and outcomes, not article bodies or session secrets. Current broker state and the configured risk mandate remain authoritative over remembered theses.
- **Live order gate:** manual approval remains the default. Automatic live dispatch requires an explicit policy and live authorization receipt; mode, confirmation, kill switch, protection, passing paper-readiness report, capability, and provenance are checked before the ordinary final order gate rechecks fresh broker state and risk. Failed paper criteria remain visible in CLI denial output while the stable denial code is preserved.
- **Cancellation and replacement:** a live MCP cancellation tool only stages a request. The stored request binds exact order identity, mode, account scope, quantity, and fill state. Owner approval is a separate CLI action. A compare-and-set transition marks dispatch before the one cancel call; ambiguous outcomes use status-only reconciliation and never blind retry. Denied or approval-expired requests continue blocking replacement while the broker order is open. Replacement becomes available only after a broker terminal status. Blind simulation changes only its local order book.
- **Time and fills:** evaluator time is private and applied to every blind quote, candle, and research query. Future observations are filtered. A decision at candle close cannot fill against that same candle; the evaluator owns later fills, fees, slippage, volume constraints, equity, and benchmarks.
- **Persistence and isolation:** SQLite transitions and unique active-cancellation indexes protect competing requests. Simulation imports neither the live broker/execution path nor network providers. Public tool responses omit session and internal cancellation-scope secrets.
- **Model/runtime boundary:** live and blind MCP order descriptions and annotations match, so the blind evaluator receives no simulation label; both identify conditional live dispatch and mark order requests as potentially destructive. Transparent simulation descriptions identify local-only effects. The shared schemas and service policies have tests outside the Claude runner. MCP-host configuration remains client-specific, as expected; trading authority and memory are not.

## Composition checks and evidence

- `uv run pytest -q`: **2,503 passed, 2 skipped, 116 subtests passed**. The skips are the optional Bedrock dependency and the absent DeepSeek API key.
- The full-suite run initially exposed a CLI regression: central authorization preserved `evaluation_failed` but discarded its failed criterion details. The shared error now carries safe display details, and the CLI shows them without changing the denial code or gate. The regression and live authorization matrix pass.
- Cancellation composition tests cover partial fills, duplicate/stale requests, approval expiry, account-scope changes, terminal and unknown outcomes, ambiguous dispatch, status-only recovery, and blocked replacement. The expiry case remains active while the broker order is open and can be explicitly re-queued.
- MCP metadata tests verify live/blind order-description and risk-annotation parity, transparent simulation's local-only disclosure, and matching schemas across clients. Research/security tests verify live/blind schema parity, bounded and dated results, no session exposure, prompt-injection isolation, and no live broker or network path in blind mode. Decision journal tests cover account/run isolation, as-of filtering, and bounded selection. Matrix and evaluator tests cover cadence-aware annualization, holdouts, run isolation, and aggregate budgets.
- `uv run ruff check .`: passed.
- `uv run lint-imports`: **4 contracts kept, 0 broken**, including simulation isolation from network, broker, and production execution.
- `project-composition-check tai`: passed.
- `git diff --check`: passed after the report edit.
- Shared MCP contract tests instantiate live and blind servers from the same factory; a separate Pact deployment contract is not applicable because these providers and consumers are not independently deployed/versioned APIs.
- SQLite-backed stores and local MCP subprocess evaluation exercise the persistence and process boundaries. No real Trade Republic order or authenticated live session was used in this verification. External provider availability and live session expiry were not tested.

## Residual risks

- The chronological autonomous evaluator currently has a Claude Code runner only. Other MCP runtimes can use the shared operations, policies, and CLI, but they do not yet have a parallel chronological-runner adapter.
- Historical prices from public data providers may use an adjustment basis different from Trade Republic execution prices. Taxes, currency conversion, corporate actions, market impact, and all execution costs are not fully represented in every scenario; reports must be interpreted using their per-run assumptions.
- Results depend on available point-in-time news and filing history. Empty historical fixtures or provider outages are coverage gaps, not evidence that no catalyst existed.
- The completed blind experiments are evaluation evidence, not proof of a repeatable market edge or future profitability.
- Graphify's semantic extraction did not include changed Markdown in this refresh; the source, specification, and documentation were reviewed directly. The repository's Spec Kit analysis helper is unavailable in this checkout because `.specify/scripts/bash/check-prerequisites.sh` is missing; the existing spec, plan, task, and contract artifacts were inspected manually.

## Composition review verdict

**PASS WITH RISKS.** The shared live and blind contracts, state ownership, gate ordering, cancellation reconciliation, and no-lookahead evaluator behavior compose under the full test and architecture suites. The project is not Claude-only at the tool and policy boundary. Live broker behavior and repeatable investment performance remain unverified.
