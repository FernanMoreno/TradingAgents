# Graphify Impact: Isolated Trading Test and Simulation Lab

## Available graph evidence

The workspace Graphify report is dated 2026-10-08 and predates the current Trade Republic implementation. It shows likely historical paths through `FakeBroker`, `tests/test_backtest.py`, `execution/runner.py`, the execution store, and the CLI, but it still includes Alpaca-era nodes. Treat these only as navigation hints and verify every path against current source.

The configured interpreter in `TradingAgents/graphify-out/.graphify_python` points to `/home/felni/.local/share/uv/tools/graphifyy/bin/python`, which is unavailable; `graphify` is not on PATH. The existing `TradingAgents/graphify-out/` is untracked workspace content.

## Impact hypothesis to verify against source

- Existing historical decision backtest may already replay model decisions but may not simulate account balances and broker fills.
- Existing `FakeBroker` and execution tests may support order lifecycle scenarios and should be reused only if they can be isolated from live execution state.
- CLI entry points may own command selection; the simulation path needs a distinct command and output root.
- Trade Republic market-data validation can supply normalized candles, but the first simulator should accept local fixtures/files and not use a live session by default.

## Refresh decision

Do not regenerate or replace `TradingAgents/graphify-out/`: the snapshot is stale, its configured interpreter is unavailable, and the directory is untracked user workspace content. Verify likely call paths directly against current source after this impact step. Refresh Graphify when its environment is restored and preserve existing output until its ownership and generation path are clear.
