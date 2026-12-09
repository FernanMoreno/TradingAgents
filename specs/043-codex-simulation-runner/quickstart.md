# Quickstart: GPT-6 Luna Historical Simulation

Prerequisites: Codex CLI installed and authenticated through ChatGPT, access to `gpt-6-luna`, and the existing validated blind scenario.

Run the same 13-review window used in the Sonnet comparison:

```bash
tradingagents sim evaluate-agent \
  /home/felni/.tradingagents/blind-evaluation/portfolio-2010-2026-validated.json \
  --model gpt-6-luna --effort high --warmup-bars 0 --every-n-bars 50 \
  --max-steps 13 --start-date 2024-06-03 --end-date 2026-12-04 \
  --no-cost-limit --run-id gpt-6-luna-high-2024-2026-write-enabled
```

Recorded result: 13 of 13 reviews completed; €10,008.33 final equity (+0.0833%), three submitted orders and three fills, versus +29.4479% for equal-weight SAP/ASML buy-and-hold. USD model cost is unknown/incomplete; token usage is recorded. The exact provider model revision was not reported. The run used only the local scenario-backed MCP, with no live broker or network research.

Codex plan quotas, rate limits, context limits, per-turn timeout, and the configured 13-review horizon still apply.
