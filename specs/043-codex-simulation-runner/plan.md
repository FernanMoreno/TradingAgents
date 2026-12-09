# Implementation Plan: Codex Historical Simulation Runner

**Branch**: `main` | **Date**: 2026-12-08 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/043-codex-simulation-runner/spec.md`

## Summary

Add GPT-6 Luna at high effort as a second provider for single-run chronological Trade Republic simulation. Invoke the authenticated Codex CLI with JSONL output, a temporary local simulation MCP server, an explicit tool allowlist, built-in tool features disabled, and ephemeral/memory-disabled settings. Add an explicit no-dollar-ceiling mode for this provider. Since Codex CLI exposes token usage but not USD cost, the evaluator must continue the finite historical replay while marking USD cost unknown and retaining token totals.

## Technical Context

**Language/Version**: Python 3.11+
**Primary Dependencies**: Typer, existing subprocess/MCP infrastructure, installed Codex CLI 0.174.0
**Storage**: Existing local report JSON, decision trace JSON, events JSONL; temporary per-turn MCP config and Codex instructions
**Testing**: pytest; existing runner/evaluator/CLI tests; real local historical replay
**Target Platform**: Linux/WSL with Codex CLI authenticated through ChatGPT
**Project Type**: Python package and CLI
**Performance Goals**: Complete 13 reviews within the configured per-turn timeout, subject to provider service availability
**Constraints**: Use only the local simulation MCP; disable shell/browser/apps/plugins and Codex memory; no Trade Republic credentials, live broker, or live research network; report unknown USD cost honestly
**Scale/Scope**: One portfolio, one historical scenario, up to 50 requested reviews per single run; scenario matrix remains dollar-budgeted and Claude-only for this feature

## Constitution Check

No project constitution file exists. User-provided project instructions require working on `main`, preserving unrelated work, using Spec Kit and Graphify for significant changes, reviewing composition, running tests and `project-composition-check`, and not committing or pushing unless requested. The proposed change follows those constraints. No architecture boundary is added solely for a checker.

## Research Decisions

See [research.md](research.md). Selected path: Codex CLI, not an API-key-based Responses integration. Use token usage from JSONL events; do not infer USD cost. Keep the existing chronological evaluator as owner of dates, portfolio state, order validation, and fills.

## Project Structure

### Documentation

```text
specs/043-codex-simulation-runner/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/codex-runner.md
├── checklists/requirements.md
└── tasks.md
```

### Source Code

```text
tradingagents/evaluation/
├── claude_code_runner.py                 # preserve current bounded Claude path
├── codex_code_runner.py                  # isolated Codex CLI adapter
└── traderepublic_agent_evaluator.py      # optional dollar budget and usage aggregation
cli/simulation_commands.py                # model alias and --no-cost-limit
tests/test_traderepublic_agent_evaluator.py
docs/simulation.md
```

**Structure Decision**: Extend the existing single-run evaluator and CLI, adding a separate Codex provider adapter alongside the Claude adapter. Keep scenario matrix dollar ceilings unchanged.

## Complexity Tracking

No constitution violation or additional architectural layer is proposed.
