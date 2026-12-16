# Research: Faster Trade Republic Agent Evaluation

## Confirmed Baseline

- 41 reviews completed in 4,235.5 seconds of Codex subprocess wall time (70.6 minutes); median 102.0 seconds, p90 118.7 seconds, maximum 140.0 seconds.
- 1,142 allowlisted MCP calls completed. The median was 23 calls per review.
- 562 `tr_research_bundle` calls all used `range_="5y"`; they accounted for 279,730,323 of 282,099,183 serialized result characters (99.16%). Median bundle result size was 559,456 characters; p95 604,989; maximum 873,893.
- One review made 42 bundles, 53 total MCP calls, and returned 24,120,017 tool-result characters.
- The report has no per-tool elapsed times. The recorded `duration_seconds` brackets the child Codex process, including model and MCP activity; it stops before the Python JSONL summarizer runs.
- Total Codex usage was 11,573,564 input tokens, of which 9,609,088 were cached, plus 190,087 output and 59,541 reasoning tokens.

## Five-Review Before/After Pilot

The same real-favorites scenario, historical window, five review dates, GPT-6 Luna model, and high effort were used before and after the change. The old run used five-year bundles by default; the new run explicitly used compact screening and only deepened shortlists.

| Measure (first five reviews) | Before | After | Change |
| --- | ---: | ---: | ---: |
| Child-process elapsed time | 467.3 s | 369.2 s | -21.0% |
| Median review duration | 91.1 s | 72.8 s | -20.1% |
| Serialized tool-result characters | 10,244,532 | 696,053 | -93.2% |
| Research-bundle result characters | 10,023,752 | 488,971 | -95.1% |
| Input tokens reported | 1,526,648 | 962,031 | -37.0% |
| Total MCP calls | 107 | 144 | +34.6% |
| Research-bundle calls | 46 | 111 | +141.3% |

All 111 new bundle calls omitted raw history. They used 90 one-year screening bundles and 21 five-year shortlist bundles (4.2 deep candidates per review on average). The additional compact screening calls reflect the full 18-instrument favorites universe; despite making more calls, result size, input tokens, and wall time fell. Codex tool-event intervals were generally under 0.1 seconds; these are provider stream boundaries, not isolated server CPU timings. This five-review pilot is a performance check, not a return-quality conclusion.

## Source Findings

- `tradingagents/evaluation/traderepublic_agent_evaluator.py::_prompt` tells the model to use a five-year bundle for every candidate.
- `.claude/agents/traderepublic_operator.md` asks for five years for long-term theses, creating a less aggressive policy than the evaluator prompt.
- `SimulatedTradeRepublicService.research_bundle` obtains candles and calls `analyze`, which selects the same bars again; it includes every candle in the candidate response and serializes the payload for fingerprinting and Pydantic validation.
- `TradeRepublicService.research_bundle` separately invokes `candles` and `analyze`; both methods request provider candles. Its news/company helpers also resolve the instrument separately.
- Both model runners use `subprocess.run(capture_output=True)` and parse the full text after the process exits. The CLI writes progress only after `run_agent_evaluation` returns.
- Chronological evaluator order is correctness-critical: it carries portfolio state and fills submitted orders on future eligible candles.

## Decisions

### Compact bundle is opt-in

New arguments default to the existing full response to protect MCP consumers. Agent instructions explicitly request no candle history or repeated portfolio context during broad screening. Deep analysis can request five years and full candles on demand.

### Reuse fetched candles instead of adding a cache

The live service must not reuse stale quote/history data across MCP calls or review timestamps. The safe local optimization is request-scoped reuse: fetch one selected series for a bundle and feed it to indicators and response construction.

### Stream JSONL without storing the transcript

Each JSONL event is handled as it arrives. The runner keeps only the final response, usage totals, safe tool arguments, hashes/sizes, and progress/timing metadata. Stderr is drained independently and discarded.

### Preserve chronological decisions

Parallelizing review dates would cause decisions to observe the wrong holdings/cash and would change next-candle fills. Only work derived from one immutable series inside a single bundle may be reused.

## Alternatives Considered

- **Lower reasoning effort**: rejected for this fix because the user explicitly selected Luna high effort; it would confound strategy quality and performance comparisons.
- **Reduce the number of review dates**: rejected as the primary optimization because it changes the experiment and skips portfolio decisions.
- **Remove full history from the MCP contract**: rejected; optional controls preserve full capability and existing defaults.
- **Persist model sessions across historical dates**: rejected because it changes memory isolation and can contaminate point-in-time decisions; the existing cache already covers most provider-reported input tokens.
- **Parallelize all model reviews**: rejected because portfolio state and fills are path-dependent.

## Spec Kit Tooling Note

The checkout has no `.specify/scripts/bash/setup-plan.sh` or `setup-tasks.sh`; `AI_WORKFLOW.md` artifacts are being created in the existing Spec Kit format manually. No extension hooks are configured.
