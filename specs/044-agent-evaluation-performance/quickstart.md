# Quickstart: Faster Agent Evaluation

## Run a blind local evaluation

```bash
tradingagents sim evaluate-agent path/to/scenario.json \
  --model gpt-6-luna --effort high --no-cost-limit \
  --warmup-bars 0 --every-n-bars 50 --max-steps 5 \
  --run-id luna-high-five-review-check
```

The runner stays chronological and uses only the scenario-backed Trade Republic MCP. It does not open a live broker or use network research. Progress appears on stderr as reviews start, every five completed tools (plus failures and order actions), and reviews finish. A heartbeat appears during long model waits. A custom runner without a `progress_callback` remains supported.

## Research depth

After reading account, favorites, and orders once, screen a holding or favorite with:

```text
tr_research_bundle(range_="1y", include_history=false,
                   include_portfolio_context=false)
```

The compact response retains the quote, indicators, candle coverage, dated research, and coverage gaps. Deepen only decision-relevant candidates (normally no more than five per review) with a five-year range. Request raw candles only for a calculation that needs them, using `include_history=true` or `tr_candles`.

Existing MCP callers remain compatible: both include flags default to `true`, preserving the full history and account/favorites context if omitted.

## Timing and privacy

The runner processes one JSONL event at a time, drains and discards stderr, and retains result hashes and serialized sizes rather than MCP result bodies. The total review duration covers the child CLI process, model/MCP activity, and stream parsing. A per-tool duration is the elapsed time between matching provider start and completion events, not isolated server CPU time.
