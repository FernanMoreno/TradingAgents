# Execution, MCP, and recovery

External clients author decisions through MCP. TradingAgents owns account state,
instrument resolution, deterministic risk checks, the journal, approvals,
broker dispatch, protection, and reconciliation. The runtime has no internal
analysis graph or fallback model. A failed or unavailable client produces no
replacement decision.

## Install and configure

```bash
pip install -e ".[execution,traderepublic]"
mkdir -p ~/.tradingagents/execution
cp deploy/examples/execution.example.yaml ~/.tradingagents/execution/execution.yaml
```

Fill every hard limit in `execution.yaml`. Missing or invalid limits disable
execution. Set `TRADINGAGENTS_EXEC_HOME` to use another state directory.
Configuration keys from the retired graph (`vote_runs`, `vote_quorum`,
`concurrency`, `budget`, checkpoints, debate, and model overrides) now fail with
an instruction to remove them.

`sizing_mode: table` applies operator-set rating weights. `llm_clipped` accepts
an external client's size only as a reduction from the table size. The server
still applies all hard limits to both modes.

For Trade Republic sign-in, set `TRADINGAGENTS_TR_PHONE` in the shell and run
`tradingagents traderepublic login`. PIN and authenticator prompts are hidden
and are not stored. Sessions use the OS keyring by default. A headless host may
select `TRADINGAGENTS_TR_SESSION_STORE=file` and a private session path with
permissions `0600`. The app does not load dotenv files. The configured live
MCP entries share `~/.local/state/tradingagents/traderepublic-session.json`;
the launcher passes its path to the server, not session cookies, PINs, or
authenticator codes.

## MCP decision flow

Register live, simulation, and shadow servers under distinct names. The
reviewed names and per-client tool tiers are in
[`tr-operator-manifest.json`](tr-operator-manifest.json). Live server sessions
use the same keyring or explicitly selected private session file as the CLI.
Agent subprocesses receive only explicitly allowlisted environment values.
The live MCP server receives the selected session-store kind and file path so
it can load the private session; authentication values stay out of client
configuration.

A decision flow uses the common tools:

1. Read `tr_decision_context` and `tr_research_bundle` for account, exact
   listing, quote, candles, dated research, and prior scoped decisions.
2. Read `tr_wait_for_trigger` when reviewing a queued event. The client must
   record the reviewed event IDs with `tr_record_decision`; the server
   acknowledges them atomically with the journal write.
3. Record one structured decision with `tr_record_decision`.
4. Preview with `tr_preview_order`. Request an order only when the mandate and
   tool tier permit it.
5. The server resolves the listing again and applies current account state,
   price, limits, authorization, idempotency, and order-state checks.

The selected client is the only decision author. The MCP server never runs a
local model after a client error, timeout, or quota failure. Decision claims
cannot grant permissions or loosen server-side limits. A `stage` request stays
pending until its owner approves it; approval rechecks broker state before one
dispatch.

## Research and market data

`tr_research_news` and `tr_research_bundle` use result schema version 2. Items
include stable source IDs, listing-scoped duplicate groups, source tier,
duplicate source IDs, and the number of distinct trusted publishers in a group.
Publisher counts describe source independence only. They do not prove an event,
create consensus, or infer event direction. Missing publication time or title
keeps the event identity unknown. Article text remains untrusted.

`tr_candles` and `tr_analyze` accept `1d`, `5d`, `1m`, `3m`, `1y`, `5y`, or
`max`. A `5y` request uses broker `max` history and clips locally. The common
validator rejects malformed OHLCV, duplicates, unordered rows, naive times,
future rows, inconsistent prices, and a mismatch when a caller supplies an
expected interval. Trade Republic does not promise one candle cadence for every
range, so responses report observed spacing instead of inventing an interval.
The validator checks selected listing currency when supplied. It never
substitutes ticker-based daily data.

Candle responses include the exact listing, currency when known, latest data
timestamp, bar count, observed median interval, largest gap, and explicit
coverage limits. Coverage rate remains unknown because the service has no
exchange calendar. Missing currency or unavailable history stays explicit; do
not treat it as confirmed input. Historical simulation applies its evaluator
time cutoff before indicator calculation and does not admit future candles.

Company profiles are current snapshots. They are not historical evidence.
Historical news and filings require source publication time and retrieval
eligibility at the decision cutoff. Provider failures produce bounded coverage
gaps; they do not get replaced by invented data.

## CLI operations

```bash
tradingagents --help
tradingagents doctor
tradingagents exec --help
tradingagents traderepublic --help
tradingagents sim --help

tradingagents exec daemon
tradingagents exec queue list
tradingagents exec audit verify
tradingagents exec evaluate --export ./evaluation
tradingagents exec shadow-ledger --account shadow:owner
tradingagents exec shadow-results --account shadow:owner
tradingagents exec redteam run --json
tradingagents sim validate path/to/scenario.json
tradingagents sim run path/to/scenario.json --run-id local-review
tradingagents sim replay path/to/decision-scenario.json
```

Retired `exec run`, `exec reflect`, `exec budget`, and graph reporting routes
have no hidden equivalent. Use external MCP research and decisions, `exec
evaluate` for verified historical outcomes, `sim replay` for offline decisions,
and `sim report` for saved simulation output.

`tradingagents exec redteam run` uses deterministic local fixtures. It does not
call an LLM. Production `assess_evidence` keeps news-derived strength unknown;
an injected extractor cannot increase order size or establish corroboration.
When evidence is absent or not strong, `evidence.weak_action` reduces buys by
`weak_fraction` or blocks them. Sells remain subject to ordinary position and
authorization checks.

## Scheduling and review events

`tradingagents exec daemon` processes approvals, expiries, reconciliation,
protection, and configured watch passes. It does not schedule an analysis
graph. `tradingagents exec agent-wake MANDATE_ID --client codex --model MODEL`
runs one market-gated session through exactly one external carrier: Claude
Code, Codex, or OpenCode. It checks account scope, mandate expiry, schedule
state, market clock, lease, and live authorization before starting. Errors do
not fall back to another client.

The systemd examples in `deploy/systemd/` install the execution daemon and an
optional external-client wake timer. The timer skips missed wakes. Enable it
only for an owner-armed mandate. Old `exec run` and `exec reflect` timers were
removed; they are not started or migrated automatically. See
[`deploy/systemd/README.md`](../deploy/systemd/README.md).

The deterministic watch can maintain protective state, apply account and
market-wide blocks, and create scoped review events. `watch.review_events` is
disabled by default. A review event goes to `tr_wait_for_trigger` for an
external client; the watch never starts analysis. The old
`watch.event_reanalysis` key is read only for migration, creates a
`legacy_event_reanalysis_migrated` audit record, and maps to review events. It
does not launch model work. Remove the old key after reviewing the new behavior.

When `watch.enabled` is true, the configuration must set
`max_quote_age_seconds`, `provider_timeout_seconds`, and
`failure_notification_threshold`. Stale, future, incomplete, or unavailable
marks cannot clear an active block. Event IDs are scoped to account, mode,
listing, and source; decision writes acknowledge reviewed IDs atomically.

## Concurrency, idempotency, and recovery

A renewable lease admits one scheduled session per execution state. A
process-shared lock serializes final risk evaluation and broker submission
across the external client, daemon, and watch. Decision, mandate, request, and
order identities are stable. Repeating the same request returns saved status;
changed terms under an existing idempotency key are refused.

Before a submitter retries work, it looks up `SUBMITTING` and `UNKNOWN` intents
by client order ID. A found order becomes submitted. A missing order or failed
lookup remains uncertain and is never resubmitted. Only an explicit broker 404
proves absence. Audit records keep the decision, gate inputs, approval, broker
response, and reconciliation linked by stable IDs.

The broker book remains authoritative for holdings and open orders. Existing
external orders reserve cash or shares. Partial fills reserve only the
remainder. Incomplete valuation or order identity blocks new exposure rather
than assuming unseen risk is zero.

## Protection and approvals

Protection is opt-in and requires explicit loss, interval, timeout, and entry
expiry limits. Trade Republic native first-fill OTO behavior is not verified;
protected entries therefore require the supported `post_fill` flow. It sends a
simple GTC buy, then places standalone broker stop-market orders for confirmed
fills. A fill can precede its stop; the journal and evaluation preserve that
coverage gap. Unknown submissions and cancellations recover using the original
client order ID and are never blindly resent.

Protected exits use the configured serial cancellation flow. It cancels only
verified locally owned orders, reconciles current holdings, submits one sale,
and restores protection for residual shares. Concurrent fills or changed
ownership abort the exit. A broker outage can prolong the uncovered interval;
evaluation reports observed timing and leaves missing timing unknown.

`tradingagents exec protect --once` performs one maintenance pass. The daemon
also maintains protection, including while the buy kill switch is active.
Recovery failures keep purchases blocked.

Every live order waits for owner approval in the default `stage` tier. The
owner can approve with `tradingagents exec queue approve INTENT_ID`; the daemon
refreshes account state and reruns the final risk gate before dispatch. A
cancellation request is also staged, uses one status-first dispatch, and does
not release reservations until terminal broker state is confirmed.

## Evaluation and live authorization

`tradingagents exec evaluate` verifies the audit chain and evaluates the
versioned daily projection at configured horizons. It preserves every intraday
decision in the journal and selects one eligible daily row with stable identity,
availability cutoff, and tie rules.

`shadow-ledger` reads verified simulated fills, fees, open orders, realized P&L,
and open exposure. `shadow-results` explicitly stores per-decision settlement
results. It is idempotent by verified source fingerprint. `tr_decision_context`
shows the newest stored result within its bounded context. A context read does
not create or settle results. Unsupported live fill accounting stays unknown
with a missing-data reason. Shadow output never counts as a live fill.

Live mode requires the configured paper-period thresholds, `allow_live: true`,
`TRADINGAGENTS_EXEC_MODE=live`, the exact confirmation phrase, a valid Trade
Republic session, and all current policy checks. Existing `go_live` thresholds
are unchanged. Tests and shadow settlement do not count as live performance.
The `live_auto_bounded` tier also needs an owner-confirmed mandate, explicit
account policy, live authorization, and final gate. Verification commands do
not send or cancel broker orders.

## Supervisor isolation

The separate supervisor receives a bounded sanitized snapshot and its own
profile. It cannot access the execution database, checkout, or broker session.
Its MCP server and scheduled examples remain distinct from the operator and
trading servers. See [`deploy/hermes-supervisor/README.md`](../deploy/hermes-supervisor/README.md)
for the offline setup and deployment gates.

## Verification

```bash
uv run pytest -m "not integration"
uv run lint-imports
```

Tests use fake brokers, local fixtures, and isolated state. They do not log in
to Trade Republic or send real orders.
