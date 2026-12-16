# Implementation Plan: Faster Trade Republic Agent Evaluation

## Summary

Reduce repeated historical research and large MCP responses, reuse candle data within each bundle, and stream model JSONL events so evaluation progress is visible and result payloads are not buffered for an entire model turn. Keep live/simulated MCP contracts aligned and preserve chronological portfolio execution.

## Technical Context

**Language/Version**: Python 3.11+<br>
**Primary Dependencies**: Typer, FastMCP, Pydantic, pandas/stockstats, Codex CLI, Claude Code CLI<br>
**Storage**: Existing evaluation JSON report/decision trace and per-turn temporary state files<br>
**Testing**: Pytest, fake Codex/Claude streams, deterministic provider/service fakes, MCP schema contract tests<br>
**Target Platform**: Linux/WSL<br>
**Performance Goals**: Compact five-year bundle response at most 10% of its full-history equivalent; one history retrieval per bundle; visible review progress; unchanged replay ledger.<br>
**Constraints**: Work on `main`; no live order path; same MCP contracts in simulation and live service; preserve current defaults for external bundle callers; maintain fail-closed tool allowlist and per-turn timeout.

## Constitution Check

- Chronological evaluation remains evaluator-owned; review calls are not parallelized.
- Live and simulated provider implementations retain one shared MCP schema.
- Compact mode omits data only when explicitly requested; full-history defaults remain backward compatible.
- Stream parsing must preserve timeout, safe error messages, redaction, and fail-closed event handling.
- Existing untracked `graphify-out/` and `uv.lock` are preserved and excluded from implementation staging.

## Design Decisions

1. Add optional `include_history` and `include_portfolio_context` controls to `tr_research_bundle`. Preserve current full/full defaults; agent prompts request compact screen values explicitly.
2. Keep the compact bundle's indicator output and its `requested_range`, `first_timestamp`, and `candle_count` metadata; add an explicit history-included field so empty history cannot be mistaken for missing coverage.
3. Extract reusable market-history helpers in both live and simulated services. Each bundle resolves identity once, reuses it for the quote, obtains candle history once, then computes indicators from those rows.
4. Update the shared operator instructions, evaluator prompt, and Claude appended prompt together: compact one-year screen for relevant holdings/favorites, no duplicate account/favorite reads, and no more than five deep five-year candidates in the normal decision flow. Use individual research tools only for a specific missing field.
5. Introduce a shared streaming subprocess utility for model JSONL, with concurrently drained and discarded stderr, event-by-event processing through a bounded queue, timeout termination, safe progress callbacks, and no retained stdout transcript.
6. Emit evaluation progress at each review boundary and MCP completion. Keep progress callback optional for custom runners.
7. Record accurate total runner duration and safe per-tool timing when available from stream event boundaries; if unavailable, report only whole-turn duration rather than inventing tool timings.

## Architecture / Data Flow

```text
CLI progress callback
  -> chronological evaluator
     -> Codex or Claude runner
        -> shared incremental JSONL process reader
           -> event summarizer (safe metadata only)
           -> local Trade Republic MCP
              -> shared MCP schema
                 -> live service OR scenario simulator
                    -> one identity/history fetch per bundle
```

## Project Structure

```text
tradingagents/research/models.py
tradingagents/traderepublic_mcp_tools.py
tradingagents/execution/broker/traderepublic/service.py
tradingagents/simulated_traderepublic_service.py
tradingagents/evaluation/process_stream.py                 # shared stream lifecycle
tradingagents/evaluation/codex_code_runner.py
tradingagents/evaluation/claude_code_runner.py
tradingagents/evaluation/traderepublic_agent_evaluator.py
cli/simulation_commands.py
.claude/agents/traderepublic_operator.md
tests/test_traderepublic_mcp.py
tests/test_traderepublic_service.py
tests/test_traderepublic_sim_mcp.py
tests/test_codex_code_runner.py
tests/test_traderepublic_agent_evaluator.py
```

## Verification

1. Add failing tests for compact/full bundle contract, shared schema, single-fetch reuse, research prompt policy, incremental stream parsing, progress callbacks, timeout/error handling, and ordered evaluator state.
2. Run focused tests after each implementation slice.
3. Run all project tests, Ruff, Import Linter, and `project-composition-check tai`.
4. Run system composition review over evaluator → runner → MCP → service → portfolio/fill ledger.
5. Run a small local scenario through both MCP modes. If credentials/model access are available, run a five-review Luna high pilot and compare MCP result characters and elapsed time with the recorded baseline; do not send live orders.
6. Refresh Graphify after code changes in an isolated output directory and review the final diff without staging existing untracked generated files.

## Risks

- Streaming subprocess lifecycle must drain both pipes, enforce timeouts, and avoid leaving MCP children running.
- Compact mode must expose clear candle coverage so the model does not infer a complete history from an omitted series.
- Provider data and indicator computations must remain point-in-time and use the exact same selected candles.
- Prompt guidance cannot hard-enforce a model's number of deep candidate calls; telemetry will measure actual adherence.
