# Order execution and news-evidence defense

`tradingagents exec` turns the portfolio manager's structured decision into a
broker order, but only through a deterministic risk gate. Paper trading uses a
local fake broker. Live orders use Trade Republic and remain off until
the operator enables the live gates (see [Live trading](#live-trading)). The
separate `traderepublic` CLI and MCP expose account, favorite, chart, and order
request workflows.

## Install and configure

```bash
pip install -e ".[execution,traderepublic]"
mkdir -p ~/.tradingagents/execution
cp deploy/examples/execution.example.yaml ~/.tradingagents/execution/execution.yaml
```

Set `TRADINGAGENTS_TR_PHONE` in the shell, then run `tradingagents
traderepublic login`. The CLI prompts for the PIN and any authenticator code;
neither is stored. Session cookies go to the OS keyring by default. Headless
hosts may explicitly select `TRADINGAGENTS_TR_SESSION_STORE=file` and a private
`TRADINGAGENTS_TR_SESSION_FILE` with mode `0600`.

`execution.yaml` has no defaults for hard limits. A missing or invalid value
disables execution (exit code 3). Set `TRADINGAGENTS_EXEC_HOME` to use another
directory.

| Setting | Meaning |
|---|---|
| `limits.allocated_capital` | Capital the system may use |
| `limits.max_position_pct` | Largest position, % of allocated capital |
| `limits.max_concentration_pct` | Largest position, % of account equity |
| `limits.max_daily_loss_pct` | Day loss that trips the kill switch |
| `limits.max_orders_per_day` | Orders sent per UTC execution date, independent of analysis date |
| `limits.price_band_pct` | Limit price distance from the reference price |
| `limits.max_consecutive_failures` | Broker failures before safe mode (reduce-only) |
| `universe` | Tickers that may be traded |
| `sizing_mode` | `table` (rating weight × max position) or `llm_clipped` |
| `rating_weights` | Weight per rating (`Buy`, `Overweight`, `Underweight`) |
| `evidence` | News-evidence rule (below) |
| `allow_live` | `false` by default; first switch for real money |
| `concurrency` | Tickers analyzed at once (1–8, default 1). Gate and order sending stay one at a time. LLM calls are capped per process by `TRADINGAGENTS_LLM_MAX_CONCURRENCY` (default 4) |

Live order limits and account cash must use EUR. Configure `universe` with the
data symbols shown by `tradingagents traderepublic watchlists`; only instruments
whose listing currency matches the account cash currency can be ordered.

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
tradingagents exec queue cancellations            # pending/uncertain cancellation requests
tradingagents exec queue cancel-approve <id>       # owner approval and one dispatch
tradingagents exec queue cancel-reject <id>
tradingagents exec queue cancel-status <id>        # status refresh only; never resends
tradingagents traderepublic account
tradingagents traderepublic watchlists
tradingagents traderepublic candles DE0007164600 --range 1y
tradingagents traderepublic analyze DE0007164600 --indicator rsi --indicator macd
tradingagents traderepublic order preview --isin DE0007164600 --side buy --quantity 2 --order-type limit --limit-price 100
tradingagents traderepublic order request --isin DE0007164600 --side buy --quantity 2 --order-type limit --limit-price 100
tradingagents traderepublic order cancel 550e8400-e29b-41d4-a716-446655440000
```

`traderepublic order request` and the MCP tool `tr_request_order` stage a
pending intent by default. Automatic live dispatch requires the separate
`allow_live_auto: true` account policy and every live preflight gate; it still
uses the normal risk checks. An owner can approve a manual order with its exact
intent ID through `tradingagents exec queue approve ID`; the daemon takes a
fresh snapshot and re-runs risk checks before dispatch.

The shared MCP server exposes `tr_request_cancel_order` to stage a cancellation
of one exact open order. It never approves or dispatches that cancellation.
Review requests with `tradingagents exec queue cancellations`, then approve one
with `cancel-approve <request_id>` or reject it with `cancel-reject`. Approval
dispatches one status-first cancellation. `cancel-status` only reconciles an
unknown or pending outcome; it never sends another cancel. Replacement orders
remain blocked until cancellation is confirmed or the broker reports another
terminal order status. The direct owner CLI `traderepublic order cancel` still
asks for terminal confirmation and reconciles once; an unknown outcome is not
retried.

## Trading MCP

Install the `traderepublic` extra as a user tool so its executable is available
outside this repository:

```bash
uv tool install --editable --python 3.12 --directory /path/to/TradingAgents '.[traderepublic]'
```

Register the stdio server globally in the clients you use:

```bash
MCP_BIN="$(command -v tradingagents-traderepublic-mcp)"
claude mcp add --scope user --transport stdio tradingagents-traderepublic "$MCP_BIN"
opencode mcp add --global tradingagents-traderepublic -- "$MCP_BIN"
codex mcp add tradingagents-traderepublic -- "$MCP_BIN"
```

Its session comes from the same OS keyring or explicitly selected private
session file as the CLI. The server exposes reads, previews, order requests, and
exact-order cancellation requests. It cannot approve requests or dispatch live
cancellation directly. The shared tool contract works with Codex, Claude,
OpenCode, the CLI, and any other MCP-compatible runtime; model-specific prompts
only guide how an agent uses those common tools.

The read-only `tr_research_news` and `tr_company_context` tools provide bounded,
dated news and available filing/profile context. News includes publication date,
provider and source link; its text is untrusted evidence. Yahoo news is bounded
to provider results and does not guarantee complete historical coverage. Company
profiles are current snapshots and are not valid for past decision dates.

`tr_candles` and `tr_analyze` accept `1d`, `5d`, `1m`, `3m`, `1y`, `5y`, or
`max`. A `5y` request is served from the broker's `max` history and clipped
locally to five years. Both tools report the requested range and actual first
timestamp/count, because Trade Republic may return less history than requested.
Check coverage before relying on long moving averages; `close_200_sma` requires
at least 200 sessions.
Historical blind simulation accepts only local point-in-time research records
whose publication/observation and retrieval timestamps are no later than its
evaluator-controlled date.

When using a private file session, configure the MCP process with
`TRADINGAGENTS_TR_SESSION_STORE=file` and
`TRADINGAGENTS_TR_SESSION_FILE=~/.tradingagents/tr-session.json`. After CLI
sign-in, the MCP can read that session without the phone number; the CLI still
requires the phone to sign in, and keyring storage still uses it as the account
key. Keep the session file owner-only (`0600`).

In WSL, set the same file-store variables before CLI sign-in so the CLI and MCP
use the same session. The phone prompt below is visible; the CLI PIN prompt
remains hidden:

```bash
export TRADINGAGENTS_TR_SESSION_STORE=file
export TRADINGAGENTS_TR_SESSION_FILE="$HOME/.tradingagents/tr-session.json"
read -r -p "Trade Republic phone (international format): " TRADINGAGENTS_TR_PHONE
export TRADINGAGENTS_TR_PHONE
tradingagents traderepublic login
unset TRADINGAGENTS_TR_PHONE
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

`limit_breaches` counts failed sampled checks from recorded account and gate
inputs: holdings, outstanding buys, allocation, concentration, cash, daily loss,
order count, price band and reserved sell quantities. The same breach can occur
in multiple samples. Checks use the limits recorded at the time; safely rejected
or clipped proposals do not count as executed violations.

Readiness also requires `risk_evidence_complete`, `equity_evidence_complete`
and complete timestamp evidence for paper duration.
Every decision must match its paper observation by run, ticker and date; every
sent or uncertain paper order needs fresh gate evidence. Approval submissions
need the approved-stage evidence. Legacy or incomplete data remains reportable
but cannot pass these criteria. Live decisions cannot supply paper performance
or coverage. The CLI verifies the hash chain before evaluating.

Drawdown uses supported paper equity samples and is `null` without at least two
samples. This is sampled account and gate compliance, not continuous intraday
risk or a reconstruction of unaudited fills. Decision dates describe analysis
horizons; they do not establish when historical account samples were taken.
`weeks` measures actual elapsed time between attributed paper observations,
using valid audit timestamps rather than analysis dates. Missing, invalid or
future observation timestamps cannot establish tenure. The report keeps the
analysis period separate from the observed UTC period. All readiness thresholds
compare unrounded calculations, including duration, drawdown and voting rates.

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
Analysis usage is grouped by the New York session date. Daily and event runs
share one session lease and the same `max_analyses_per_day` counter.

Daily admission reserves all `vote_runs` analyses for each ticker. A quota error
blocks new analyses across the run, including votes of an already admitted
ticker; that ticker cannot produce an order from its remaining votes. Analyses
already running may finish. Votes skipped before starting do not count as failed
analyses in `exec budget`.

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

Each vote has its own checkpoint and output identity. Pending outcomes settle
once before voting; only the consensus enters decision memory, including a
consensus that has no executable quantity. All execution graph clients close
when the run finishes or fails.

## Execution coordination and recovery

A renewable lease admits one execution run per state database. The lease uses
a unique owner token even when two runs share the same date. A process-shared
file lock serializes portfolio revalidation and submission with the pending
approval worker. Keep every sender on the same state database path.

Before submission, execution and pending workers look up `SUBMITTING` and
`UNKNOWN` intents by client order ID. A found order becomes `SUBMITTED`; a
missing order or failed lookup stays uncertain and is not submitted again.
Only an explicit broker 404 means absent. This recovers acknowledgements.
Protective-stop recovery uses its own durable operation journal described below.

## Protective stops and paper post-fill entries

An explicit `protection` section enables maintenance of existing long,
whole-share positions. The operator-selected maximum price loss is 5%; it is
configuration, not a hidden default. A stop-market order is GTC and uses the
verified position cost. Its floor rounds upward to the price increment and
never loosens an existing managed floor. Missing account identity, cost,
prices or complete order observations blocks new purchases. Existing external
sell orders reserve shares and are never silently cancelled or adopted.

`exec protect --once` performs one maintenance pass. Run and daemon also
maintain protection before analysis and purchases, including under the entry
kill switch. Daemon scheduling uses monotonic time, yields between pending
intents and records lateness. With protection enabled,
`confirmation_timeout_seconds` bounds Trade Republic HTTP/WebSocket operations
inside the locked maintenance pass. A timeout after dispatch preserves an
unknown result and the original client order ID. The adapter does not retry an
order or cancellation after an ambiguous response; a missing order lookup is
not treated as proof that no order was sent.

The operation is journalled before submission. Lost replies and ambiguous
results retain the same client order ID; an absent lookup does not authorize
blind resubmission. Recovery or notification failures keep purchases blocked.
Human approval does not remove an existing stop. Native first-fill OTO and IOC
semantics are not claimed for Trade Republic; only supported capabilities pass
the live gate.

Trade Republic exposes standalone stop-market orders, but the adapter has not
verified native first-fill OTO behavior. The default
`entry_protection_mode: native_first_fill` therefore refuses protected entries.
Explicit `post_fill` uses a GTC limit BUY and places standalone GTC stops for
confirmed fills; it records the interval in which the position has no active
stop.

To use asynchronous protection, begin in paper and explicitly set
`entry_protection_mode: post_fill` in the protection section. This sends a simple
GTC limit BUY, then places standalone GTC stop-market orders for acquired whole
shares. It does not attach held OTO children. An immediate maintenance pass
follows the submission; subsequent passes repair any deficit from later partial
fills. The existing risk limits, evidence sizing and approval requirements still
apply. A fill can precede its stop: protection depends on the process and broker
until the stop is confirmed active. Once active, the stop resides at the broker.

Before submission, a separate SQLite journal freezes the account, request,
protection policy, tighter analysis stop, original session close and entry
expiry. Unknown parent acceptance blocks further buys and recovers by the same
client order ID; a missing lookup never authorizes a second BUY. Restart uses the
original deadline, including when the broker now reports tomorrow's close.
`entry_expiry_minutes_before_close` cancels only verified local simple GTC BUY
parents; terminal evidence and fresh holdings are required. Legacy adoption
still needs the actual submission day, current session and historical account
gate evidence. Native grouped parents remain unsupported.

Cancellation is persisted before the request. Acknowledgement alone does not
release reservations; uncertain/restarted operations query the same parent and
never blindly resend cancellation. Only matching terminal evidence plus fresh
holdings/open orders allows completion. Partial acquired shares receive existing
position maintenance, and their separate stops are kept. Expiry does not rewrite
submitted intent states, daily counters or historical entry coverage.
Existing holdings receive repair priority before expiry IO. Residual shares are
checked afterward using the same remaining confirmation budget. Only a proven
pre-dispatch failure can return a cancellation to its prepared state for retry.
Live maintenance of existing
positions has separate explicit live authorization; it does not enable entries.

Evaluation exposes first-fill coverage and actual stop-fill loss/slippage.
Post-fill diagnostics record acquired, covered and uncovered quantities, timing
from broker timestamps when available, and observation bounds otherwise. Unknown
timestamps remain unknown. A gap beyond the configured pass interval is a breach;
asynchronous coverage never counts as native first-fill protection.

For explicit `post_fill`, live readiness uses validated paper post-fill history
instead of the native 100% first-fill criterion. Every submitted paper BUY in
the report must use post-fill and have scoped preparation and exposure observations, known broker timing,
complete latest observed coverage, and no observed interval breach. Unfilled or
unobserved entries and unknown timing do not qualify. The current explicit pass
interval and loss policy also apply; changing policy changes the report
fingerprint. These checks qualify measured asynchronous protection, not
uninterrupted coverage between observations. All ordinary paper performance,
risk and evidence criteria still apply. Live still requires both operator
switches, the confirmation phrase and human approval of every order. No live
configuration or worker is enabled automatically.

A queued live post-fill entry stays bound to its original account and request.
The human decision must precede queue expiry. Final revalidation refuses account
drift or a changed approved quantity; a fresh proposal and approval are required.
Missing evidence is unknown; repairing an old position never certifies its
original entry as protected. A stop-market order does not guarantee its fill
price during a gap. Omitting `protection` preserves historical paper research;
it does not qualify live trading or certify protection. Native first-fill and
atomic-transfer qualification remain separate from the post-fill implementation.


Explicit post-fill discretionary exits support the entire held whole-share
position. The queued request records `exit_protection_mode: serial_cancel` and
the exact approved market or limit order type before approval. Requested
partial-position exits, fractional shares, unknown ownership or a changed
protection mode refuse before cancellation. Ordinary risk/evidence checks and
live human approval still apply; an approved quantity or price bound never
changes during recovery.

The exit journal freezes the account, request, protection floor and source
orders before mutation. Verified local entry remainders are cancelled and
confirmed while existing stops remain active. A concurrent fill aborts the exit.
Only proven locally owned standalone stops may then be cancelled. A complete
fresh holdings/order check must still match the authorized quantity before one
simple GFD SELL is sent. Trade Republic has no verified IOC semantics: if the
order remains open or partially filled, the coordinator journals and sends one
cancel for its remainder, then reconciles fresh holdings before restoring stops
for residual shares. It never submits a second sale or retries an uncertain
cancel.

Cancellation acknowledgements and missing orders do not prove terminal state.
Unknown GFD acceptance or cancellation retains its worst-case share reservation,
blocks buys and recovers by the original client ID. Restart before dispatch
aborts the planned sale; restart after dispatch queries it and never blindly
resends a cancel. Confirmed terminal fills and
fresh holdings permit restoration of stops for residual shares at least at the
frozen floor. Unrelated stops and external orders are never adopted or cancelled.

This serial transfer has an uncovered interval. Evaluation records actual
broker cancellation/activation/fill timestamps when available and observation
bounds otherwise; missing timing is unknown. Observed interval breaches remain
visible. Exit history adds a scoped post-fill readiness check, without claiming
continuous or atomic protection. A broker outage can prolong the gap.

Offline fake-transport tests prove the client contract, not Trade Republic
availability or execution latency. Tests never use a real session or send or
cancel a real order.

Fresh gates include complete outstanding broker orders and local sends still
missing from broker visibility, across all dates. Remaining buy quantities
reserve cash at their limit prices and capacity in the same symbol. Remaining
sell quantities reserve held shares; expected sale proceeds do not fund new
buys. Partial fills reserve the remaining quantity. Pending cancellation or
replacement keeps the reservation until a terminal broker status is confirmed.

New purchases also fit `allocated_capital` after all account position market
values and outstanding buy limit commitments, including external holdings and
orders. Per-symbol sizing keeps its reference-price convention. Evaluation uses
the captured reference price for known local outstanding orders and a limit
price for external orders; cash and aggregate allocation always reserve limits.
Missing valuation, incomplete order metadata or an unpriceable outstanding buy
blocks new exposure. Reducing sells still require complete share reservations.
The Trade Republic adapter treats missing order identity, price, or valuation
data as incomplete rather than assuming the unseen orders have no risk.

The effective sending day is stored as `execution_date` immediately before
each fresh gate, including approval processing. `--date` remains the analysis
date and preserves order identity; it cannot reset the daily sending counter.
For legacy intents without an execution date, a valid original sending result
in the verified audit chain supplies UTC daily attribution. Later reconciliation
cannot move that date. Without trustworthy sending evidence, the intent
conservatively reserves a daily slot on every queried day; an old analysis date
cannot release capacity. Historical rows are not rewritten.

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

## Deterministic account watch

The daemon can check account risk between analyses without calling an LLM. The
watch is opt-in: omitting `watch` or setting `enabled: false` keeps the existing
schedule. When enabled, it checks broker risk and quote conditions during
regular market hours at `interval_seconds` (default 300), applies the existing
daily-loss kill switch, and records each pass, skip, condition transition and
action in the audit. When event reanalysis is enabled, SEC filing checks also
run while the market is closed; the broker risk/quote checks remain market-hour
only.

Position loss is calculated from a long whole-share position's average entry
price to a fresh sell-side bid. The default threshold is 8%. Missing cost,
fractional or short quantities, missing marks, future timestamps and stale
quotes are skipped and audited; none can become a fabricated 100% loss. The
supported `position_action` values are `notify`, `block` and `close`. `block`
(the default) also notifies and blocks new buys of that ticker through the end
of the New York session; price recovery does not clear that block. `notify`
does not block orders. `close` proposes the exact full whole-share quantity
through the ordinary risk gate, audit and approval flow. With post-fill
protection enabled, the existing 028 exit coordinator serially handles its
stop. A live close still waits for a person; its approval notice is durable
and retries after delivery failure. SQLite grants one daemon a time-limited
claim before it sends an alert, renewed while the notifier is working; a crashed
sender becomes retryable when its claim expires. A close notice is suppressed
after its intent leaves human approval, and recovery rebuilds its text from a
durable pending intent if interruption occurred before the notice was stored.
Delivery is at least once: a crash after the notifier accepts a message but
before its receipt is stored can cause a retry.
Any active kill switch or gate refusal prevents the close. Durable per-session
action identities prevent another close after a restart or repeated pass.
Partial reductions are unsupported.

Optional `spy_drop_pct` and `vix_high` thresholds add independent market-wide
buy blocks. Trade Republic supplies timestamped favorite quotes; VIX uses a
timestamped intraday Yahoo Finance observation. Fresh recovery data
clears only the matching condition. Missing, stale or future data is audited
and cannot clear an active block. Per-symbol errors do not discard another
symbol's valid mark: a VIX outage does not suppress SPY evaluation, and one
stale position does not suppress fresh positions. Exact SPY and VIX threshold
values do not activate a condition; the observed move must cross the configured
level. A remaining configured condition continues to block new buys. Both
providers have explicit time limits and no fallback; whole-provider failures
and partial-data skips notify after `failure_notification_threshold`
consecutive failures. Failed action alerts remain queued across session changes
and can be retried while the market is closed; messages retain their original
session date. Only a fully successful pass resets that streak.

When `watch.enabled` is true, `max_quote_age_seconds`,
`provider_timeout_seconds` and `failure_notification_threshold` are required.
Review these bounds for the data source and deployment before enabling the
watch. `exec daemon --once` performs one watch pass and retains its normal queue
pass. The watch never runs an analysis graph.

### Event-triggered reanalysis

Event reanalysis is opt-in under `watch.event_reanalysis`; it stays disabled in
the example configuration. Enabling it requires `watch.enabled: true` and an
explicit `budget.max_analyses_per_day`. The watch polls SEC 8-K and 8-K/A
submissions no less often than `watch.interval_seconds`; its short-lived cache
is also the artifact read by the ordinary news-evidence path. Filings accepted
after the ticker's latest `analysis_started` event can create a trigger. The
first enabled pass records a baseline and does not backfill older filings. A
SEC outage is audited and leaves the account-risk pass running.

The same watch pass can compare a fresh quote midpoint with `previous_close`.
Only an absolute move strictly greater than `gap_threshold_pct` triggers; a
missing, stale, future or invalid mark is recorded as skipped. Both event
sources apply `cooldown_hours` and only consider tickers that are currently held
and in `universe`. Filings use their EDGAR accession as the source identity;
gap sources use ticker plus New York session date. SQLite deduplicates sources
and merges new sources into a ticker's only queued or running job, even during
cooldown. Cooldown starts when an event analysis attempt starts; a trigger that
is still queued does not start the timer. Closed-market filings remain queued
until an open session.

Each admitted job uses the configured `vote_runs` analysis units and counts
toward `max_triggered_reanalyses_per_day` by New York session date. Admission
reserves the analysis units still required by the current Spec 031 plan before
spending event capacity; jobs that do not fit remain queued for a later session.
The cap notice is attempted once per account, mode and session date. A single
background worker runs events through the same ticker executor, voting,
evidence, risk gate and approval path as `exec run`, while the daemon continues
its watch, protection and approval passes. The order identity remains
`exec-<trade_date>` plus ticker, date and side; an event source cannot create a
second identity. `exec daemon --once` waits for at most one event job.

## Hermes supervisor (offline adapter)

`deploy/hermes-supervisor/` contains the read-only MCP adapter, a digest-pinned
derived-image recipe, a network-disabled one-shot Compose service, and inactive
policy/systemd examples. Hermes sees a sanitized snapshot and a private profile;
it does not receive TAI's execution database, checkout, or broker credentials.
The local usage ledger requires a provider-side hard cap before admitting a
task and blocks later tasks when usage is unknown. The default task and MCP
server remain disabled, and the Compose profile has no network.

The offline implementation has not installed or started Hermes, built or run
its image, configured a provider credential, enabled its timer, or sent a
message. Follow [the supervisor deployment notes](../deploy/hermes-supervisor/README.md)
only after the separate operator pilot gate is reviewed. Offline tests and
synthetic evaluation do not count as the 10-case, five-session pilot.
The evaluator accepts synthetic reference cases and separately collected
outcomes; missing review-time or provider-cost measurements remain unknown.
See the deployment notes for its offline command and input format.

## Live trading

Live trading needs all of the following:

1. `allow_live: true` in `execution.yaml`.
2. `TRADINGAGENTS_EXEC_MODE=live`.
3. `TRADINGAGENTS_LIVE_CONFIRM="I accept real-money trading"`, typed exactly.
4. Enabled `post_fill` protection and a passing paper evaluation. Native
   first-fill protection is not supported by this adapter.
5. A valid Trade Republic session saved by `tradingagents traderepublic login`.

If any of these is missing, the command exits with code 3. A live run prints
a red banner and writes a `live_run` audit event. Every live order waits for a
human approval, whatever the policy says.

An MCP order request remains in the local queue until the owner uses the CLI to
approve the exact intent. The execution daemon then rechecks the live account
and risk limits before sending it.

## Tests

```bash
pytest -m "not integration"                      # offline suite
pytest -q tests/test_traderepublic_*.py           # fake HTTP/WebSocket transport
lint-imports                                     # graph/agents never import execution
```
