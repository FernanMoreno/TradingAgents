# Codex Runner Contract

## Input

The evaluator passes one prompt, scenario path, historical `as_of`, simulated portfolio snapshot, order-log path, decision-journal path, isolated work directory, model alias/effort, and optional USD budget (`null` for the explicit no-cost-limit run).

## Codex invocation

- Use `codex exec --json --ephemeral` in a temporary directory outside the repository.
- Set model and reasoning effort explicitly.
- Configure only required local stdio server `trade_republic`, with the same `tr_*` allowlist as the Claude simulator.
- Disable direct shell/execution, apps/plugins, browser/search, and image tools; keep Code Mode host only as the GPT-6 Luna MCP orchestrator; disable Codex memory generation/use.
- The MCP command must invoke `tradingagents.traderepublic_sim_mcp_server --blind --defer-fills` with evaluator-owned paths.
- Do not pass an application USD cost limit to Codex; do not set a fabricated Codex USD cost.

## Output

- Parse `item.completed` MCP calls and final agent messages, and the final `turn.completed.usage` counts.
- Keep only allowed Trade Republic calls; record hashes/lengths of tool results, not full result payloads.
- If a shell, browser, app, web, image, file-change, or unknown item is emitted, fail closed. Allowed Code Mode orchestration must result only in allowlisted MCP calls and agent messages in the recorded item stream.
- Return `cost_usd: null` and `cost_reported: false` unless a valid numeric USD cost appears in a supported event.
- Suppress raw stderr and authentication details from user-facing errors.
