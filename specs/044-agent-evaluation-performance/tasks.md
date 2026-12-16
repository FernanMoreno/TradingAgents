# Tasks: Faster Trade Republic Agent Evaluation

## Phase 1: Research bundle contracts

- [x] T001 [US1] Add failing tests for compact/full-history and context controls in `tests/test_traderepublic_service.py` and `tests/test_traderepublic_sim_mcp.py`.
- [x] T002 [US1] Add failing MCP schema assertions for shared live/simulation tool registration in `tests/test_traderepublic_mcp.py` and `tests/test_traderepublic_sim_mcp.py`.
- [x] T003 [US2] Add failing tests proving one identity resolution and one candle retrieval per bundle in `tests/test_traderepublic_service.py` and `tests/test_traderepublic_sim_mcp.py`.
- [x] T004 [US1] Add explicit history/context markers and optional bundle controls in `tradingagents/research/models.py` and `tradingagents/traderepublic_mcp_tools.py`.
- [x] T005 [US2] Reuse one validated candle series and resolved identity for quote, bundle history, and indicators in both Trade Republic services.

## Phase 2: Agent research policy

- [x] T006 [US1] Add failing prompt-policy tests for compact one-year screening, five-year shortlist depth, and avoiding duplicate follow-up reads in `tests/test_traderepublic_agent_evaluator.py` and `tests/test_traderepublic_operator.py`.
- [x] T007 [US1] Align evaluator, Claude runner, and shared operator research instructions.

## Phase 3: Stream model output and report progress

- [x] T008 [US3] Add process-stream tests for incremental delivery, large events, discarded stderr, heartbeat callbacks, timeout termination, and spawned-child cleanup in `tests/test_process_stream.py`.
- [x] T009 [US3] Add Codex/Claude tests for malformed JSONL, safe progress, result hashes/sizes, and per-tool timing in `tests/test_codex_code_runner.py` and `tests/test_traderepublic_agent_evaluator.py`.
- [x] T010 [US3] Add evaluator/CLI progress tests for ordered review start/completion, payload filtering, and custom-runner compatibility in `tests/test_traderepublic_agent_evaluator.py`.
- [x] T011 [US3] Implement shared bounded JSONL subprocess streaming in `tradingagents/evaluation/process_stream.py`.
- [x] T012 [US3] Adapt Codex and Claude runners to incremental parsing and safe progress in their runner modules.
- [x] T013 [US3] Emit review/tool progress and accurate whole-turn duration in the evaluator and simulation CLI.

## Phase 4: Documentation and verification

- [x] T014 [US1, US3] Document staged history depth, compact bundle flags, compatibility defaults, and progress output.
- [x] T015 [US2] Record verified Graphify impact and live/sim composition boundaries in `graphify-impact.md`.
- [x] T016 Run focused tests, full offline project tests, Ruff, Import Linter, and configured project composition check; record evidence in `composition-review.md`.
- [x] T017 Perform system-composition review and final diff review while preserving existing untracked files.
- [x] T018 [US3] Run a five-review local GPT-6 Luna high pilot and compare tool-result volume and elapsed time with the 41-review baseline; use no live broker.

## Dependencies

- T001-T003 precede T004-T005.
- T006 precedes T007.
- T008-T010 precede T011-T013.
- T014-T018 depend on all implementation phases.

## Independent Test Criteria

- US1: Shared live/simulation MCP schemas match; compact response omits candles and duplicated context, preserves indicators/coverage, and full mode still returns the complete history.
- US2: Each bundle uses one history fetch and the replay still respects historical timestamps and later-candle fills.
- US3: Large JSONL events are parsed incrementally; progress contains no private payloads; timeout, fail-closed events, usage, and final response remain correct.

## Implementation Strategy

1. Tests were landed before source changes for each slice and their red failures were observed.
2. The shared bundle schema and both service paths were completed before prompt changes.
3. The common process-stream utility was completed before adapting either model runner.
4. Preserve chronological review order and use the same model effort and scenario for the five-review performance pilot.
