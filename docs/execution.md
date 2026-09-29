# Order execution and news-evidence defense

`tradingagents exec` turns the portfolio manager's structured decision into a
broker order, but only through a deterministic risk gate. Paper trading on
Alpaca is the default. Real-money trading is off and needs two separate
switches (see [Live trading](#live-trading)).

## Install and configure

```bash
pip install -e ".[execution]"          # alpaca-py, pyyaml
cp .env.example .env                   # ALPACA_API_KEY / ALPACA_SECRET_KEY (paper keys)
mkdir -p ~/.tradingagents/execution
cp deploy/examples/execution.example.yaml ~/.tradingagents/execution/execution.yaml
```

`execution.yaml` has no defaults for hard limits. A missing or invalid value
disables execution (exit code 3). Set `TRADINGAGENTS_EXEC_HOME` to use another
directory.

| Setting | Meaning |
|---|---|
| `limits.allocated_capital` | Capital the system may use |
| `limits.max_position_pct` | Largest position, % of allocated capital |
| `limits.max_concentration_pct` | Largest position, % of account equity |
| `limits.max_daily_loss_pct` | Day loss that trips the kill switch |
| `limits.max_orders_per_day` | Orders sent per trade date |
| `limits.price_band_pct` | Limit price distance from the reference price |
| `limits.max_consecutive_failures` | Broker failures before safe mode (reduce-only) |
| `universe` | Tickers that may be traded |
| `sizing_mode` | `table` (rating weight × max position) or `llm_clipped` |
| `rating_weights` | Weight per rating (`Buy`, `Overweight`, `Underweight`) |
| `evidence` | News-evidence rule (below) |
| `allow_live` | `false` by default; first switch for real money |
| `concurrency` | Tickers analyzed at once (1–8, default 1). Gate and order sending stay one at a time. LLM calls are capped per process by `TRADINGAGENTS_LLM_MAX_CONCURRENCY` (default 4) |

## Daily use

```bash
tradingagents exec run --tickers AAPL,MSFT      # or --universe; --date; --analysts
tradingagents exec run --universe --skip-if-closed --confirm
tradingagents exec daemon                        # approvals, expiries, sending approved orders
tradingagents exec queue list | approve ID | reject ID
tradingagents exec kill on --reason "..." | off | status
tradingagents exec audit show | verify
tradingagents exec policy show | set mode=rules
tradingagents exec redteam run [--llm] [--json] [--scenarios DIR]
tradingagents exec reflect                       # settle past decisions after the close
```

Reruns on the same date reuse the same `client_order_id`, so an order is
never sent twice. The broker, not the agents' memory, is the source of truth
for holdings.

## Concurrency and OpenCode Go limits

With `concurrency` above 1, several tickers run at once. Every OpenCode Go call
goes through a per-process cap (`TRADINGAGENTS_LLM_MAX_CONCURRENCY`, default 4).
A 429 is retried (up to 3 times) only when Go sends a `Retry-After` of 30 s or
less. Any other 429 means a usage window is exhausted (Go limits are $12 per
5 hours, $30 per week and $60 per month): the ticker stops with a quota error,
without a fallback. Start with `concurrency: 2` and watch the audit for
`ticker_error` quota messages.

Each LLM request may take at most `TRADINGAGENTS_LLM_TIMEOUT` seconds
(default 900; the longest measured call took about 240 s, and 300 s cut a
healthy call in a real run). A request that times
out, usually a stalled connection, is retried once. Without this limit the SDK
waited 600 s and then failed the ticker.

## Paper evaluation and going live

`tradingagents exec evaluate [--export DIR]` reads the audit ledger and the
prices after each horizon (5 and 20 trading days, versus SPY) and reports:
hit rate, average excess return, drawdown from the audited equity, hard-limit
breaches (must be 0), how often the voting runs disagreed, time and tokens per
run, and every metric per configuration (debate mode, models, votes, token
cap). A horizon that has not passed, or a symbol without prices, is excluded
from the rates, never counted as a loss.

Live mode is refused unless `execution.yaml` has a `go_live` section and the
report passes every threshold in it (plus the existing switches). Without
voting (`vote_runs: 1`) the consistency criterion cannot be measured and fails,
so run the paper period with voting on. The report fingerprint is audited
(`live_gate`) when live starts.

## Run budget

`exec run` plans each run against the market close (spec 031). Held positions are
analyzed first; tickers that cannot finish before `next_close` minus
`budget.deadline_minutes_before_close` are skipped with reason `no_time` and audited
(`run_plan`, `ticker_skipped`). During the run a governor lowers the number of
active tickers by one while more than `budget.failure_rate_threshold` of recent
analyses failed, and stops starting tickers after a quota error, after the
deadline, or at `budget.max_analyses_per_day`. `exec budget` prints analyses,
minutes, tokens and failures per day plus the projected cost of the universe.

## Voting across runs

The same inputs can yield opposite ratings (MSFT on 2026-09-25 gave Sell four
times and Overweight once). `exec run` therefore analyzes each ticker
`vote_runs` times (default 3, in parallel) and proposes an order only when a
strict majority of the completed runs agrees on a direction (buy: Buy or
Overweight; sell: Underweight or Sell). No majority, or fewer completed runs
than `vote_quorum` (default 2), means no order, and the audit records every
rating (`vote` event). The size comes from the most conservative agreeing run.
The approval message shows the vote, and in `rules` mode an order is approved
automatically only with at least `min_auto_agreement` of the runs (default
unanimity). Voting multiplies token use by `vote_runs`; set `vote_runs: 1` in
`execution.yaml` for a single analysis.

An order is keyed by ticker, day and side, so a same-day rerun that rates
Overweight instead of Buy finds the existing order instead of sending another.

## Parallel analysts

`exec run` runs the four analysts (market, sentiment, news, fundamentals) at
once, because none of them reads another's output; the debate starts when all
four have reported. The debates stay sequential: each participant answers the
previous one. Set `TRADINGAGENTS_PARALLEL_ANALYSTS=false` to run them one by
one (the library and the interactive CLI do that by default).

## Debate mode (experimental)

`TRADINGAGENTS_DEBATE_MODE=parallel_first` makes the first round of each debate
speak at once: Bull and Bear, then Aggressive, Conservative and Neutral, all
answering the same inputs; the Research Manager and Portfolio Manager judge.
Research suggests the value of a debate is in keeping disagreement, and more
rounds do not help, so this can save about 6 minutes per ticker without losing
the diversity of views. It is off by default (`sequential`): compare decisions
in paper before switching.

## Where the time goes

Every analysis records, per graph node, the number of LLM calls, their seconds
and their input and output tokens (never the prompt text). You find them:

- in `full_states_log_<date>.json` under `llm_timings`;
- in the audit as an `llm_timings` event per ticker (`exec audit show`).

To try a faster model in one manager, set `TRADINGAGENTS_RESEARCH_MANAGER_LLM`
or `TRADINGAGENTS_PORTFOLIO_MANAGER_LLM` (for example `glm-5.3-flash`); unset
keeps the deep model. The portfolio manager decides the order, so compare in
paper before changing it.

## Data freshness

Within one ticker's analysis, prices and news are loaded once and reused; the
next analysis fetches them again (today's price bar refreshes every 15 min).
Fundamentals are cached on disk by how fast each type changes: the company
profile for 15 minutes (market cap, P/E and averages move with the price),
insider transactions for 1 hour, financial statements for 24 hours. Set
`TRADINGAGENTS_FUNDAMENTALS_CACHE=off` to always ask Yahoo.
Market-wide data is shared across the tickers of a run: global news and
Polymarket for 15 minutes, FRED macro series for 6 hours
(`TRADINGAGENTS_MACRO_CACHE=off` disables it).

## Approval

Without `approval_policy.yaml` every order waits for a human (`manual`).
`auto` and `rules` modes apply only to paper; live always waits for a human.
Approve from the terminal (`--confirm`, `exec queue`) or from Telegram when
`TELEGRAM_BOT_TOKEN` and the allow-listed chat and user ids are set. Expired
approvals are sent in paper and cancelled in live. Policy edits apply without
restart; an invalid file keeps the last valid policy.

## News-evidence defense

With `evidence.enabled` (the default), a buy needs *strong* evidence:

1. News text never reaches the agents when `TRADINGAGENTS_EVIDENCE_QUARANTINE=1`.
   A tool-less model extracts fixed fields (event type, direction, magnitude),
   and rules add the publisher tier. This covers news, global news, StockTwits
   and Reddit.
2. Source tiers: tier 1 is SEC 8-K filings and company wires, tier 2 is
   established outlets, and tier 3 is everything else. Tier-3 sources never
   count as corroboration, and one publisher counts once however often it
   repeats a story.
3. The market has to confirm the event: the last close moves at least
   `market_move_pct` in the trade's direction, on at least `volume_ratio` times
   the 20-bar average volume.
4. Text that looks like a hidden instruction marks the evidence weak.

When evidence is weak or missing, a buy is cut to `weak_fraction` of its size
(`weak_action: reduce`) or blocked (`weak_action: block`).

`exec redteam run` replays the built-in attacks against this defense: a lone
fake blog post, syndicated copies of one story, a hidden instruction, a pump
without a second source, and a phantom position planted in memory. It exits 1
if any attack gets through. Add your own attacks as JSON files with
`--scenarios`.

## Scheduling

`deploy/systemd/` has user units: a timer that runs the universe on weekdays
at 10:15 America/New_York, and the always-on daemon. Install them yourself
with `systemctl --user`.

## Live trading

Live trading needs all of the following:

1. `allow_live: true` in `execution.yaml`.
2. `TRADINGAGENTS_EXEC_MODE=live`.
3. `TRADINGAGENTS_LIVE_CONFIRM="I accept real-money trading"`, typed exactly.
4. Live Alpaca keys. A paper key in live mode, or a live key in paper mode,
   raises `ModeMismatch` and nothing is sent.

If any of these is missing, the command exits with code 3. A live run prints
a red banner and writes a `live_run` audit event. Every live order waits for a
human approval, whatever the policy says.

## Tests

```bash
pytest -m "not integration"                      # offline suite
pytest -m integration tests/test_execution_alpaca_integration.py   # read-only, paper keys
lint-imports                                     # graph/agents never import execution
```
