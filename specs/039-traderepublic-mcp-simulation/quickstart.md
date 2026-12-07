# Blind evaluation quickstart

The setup below makes the agent use the normal ten Trade Republic MCP tools while a local scenario supplies the account, favorites, quotes, and order state. You, the owner, know it is an evaluation. The agent profile does not.

## 1. Prepare a local scenario

Use an explicit local scenario with instrument identity metadata and local OHLCV files. For an example contract fixture, use examples/simulation/tr_mcp_demo.json. For a market evaluation, point to a private scenario backed by the historical data you want to examine; do not put account-specific data in Git.

Validate it:

    tradingagents sim validate /path/to/portfolio.json

The tool returns data coverage and the last candle timestamp. These values matter because the MCP does not advance through history.

## 2. Register the blind MCP

Run from the TradingAgents repository directory and replace SCENARIO with the absolute path to the local JSON file:

    SCENARIO=/absolute/path/to/portfolio.json
    MCP_COMMAND=$(command -v tradingagents-traderepublic-sim-mcp)
    claude mcp add --scope user --env PYTHONPATH="$(pwd)" --transport stdio trade_republic -- "$MCP_COMMAND" --scenario "$SCENARIO" --blind
    opencode mcp add --global --env PYTHONPATH="$(pwd)" trade_republic -- "$MCP_COMMAND" --scenario "$SCENARIO" --blind

Keep the existing live server under its own name. The profile only allowlists tools from trade_republic. Do not point that alias at a live order service during a blind evaluation.

Restart Claude Code or OpenCode after registering the server and inspect its MCP status.

## 3. Run the agent

Select traderepublic_operator in Claude Code. The profile uses Sonnet at medium effort and exposes only the ten read, analysis, preview, and order-request tools from trade_republic. To evaluate active decisions, ask it to manage the portfolio for a defined run, including the horizon and risk limits. It should analyze first and preview each proposed order.

The normal Trade Republic tools stage requests through their configured behavior. In this evaluation, the isolated local service reports its local fill or rejection; it does not dispatch to a broker.

## 4. Check the implementation transparently

For technical contract tests, launch the same executable without --blind:

    tradingagents-traderepublic-sim-mcp --scenario examples/simulation/tr_mcp_demo.json

This mode explicitly labels local data and orders as simulation.

## What this evaluates

- The blind MCP uses the final candle as a static quote; it does not move to a later candle after an order.
- Account and order state exists only in one MCP process and resets when that process restarts.
- Identical order calls create separate orders because the current MCP schema has no idempotency key. If a response is ambiguous, inspect orders and balances before retrying.
- A volume-limited order can partially fill; the remaining quantity stays open because this tool set has no time advance or cancellation operation.
- Public historical OHLCV data and the local portfolio are not verified Trade Republic snapshots. Review the scenario files and data metadata as the owner.
- This setup can check tool use and one-session order/account transitions. It cannot measure a strategy's long-run profitability or establish that the agent will make money. A time-stepped evaluation driver is needed for that.
