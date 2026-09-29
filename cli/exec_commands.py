"""`tradingagents exec`: run analyses into the broker (paper by default), kill switch, audit.

Exit codes: 0 ok, 2 bad arguments, 3 execution disabled (config, mode, kill switch).
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from tradingagents.execution.approval import ApprovalPolicy, PolicyStore
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionDisabled, load_execution_config
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore

console = Console()
exec_app = typer.Typer(help="Order execution behind the deterministic risk gate (paper by default).")
kill_app = typer.Typer(help="Kill switch: block every new order until an operator turns it off.")
audit_app = typer.Typer(help="Inspect and verify the hash-chained audit ledger.")
policy_app = typer.Typer(help="Approval policy: which orders wait for a human (applies without restart).")
queue_app = typer.Typer(help="Orders waiting for approval.")
redteam_app = typer.Typer(help="Adversarial bench: replay news attacks against the defenses.")
exec_app.add_typer(kill_app, name="kill")
exec_app.add_typer(audit_app, name="audit")
exec_app.add_typer(policy_app, name="policy")
exec_app.add_typer(queue_app, name="queue")
exec_app.add_typer(redteam_app, name="redteam")

DISABLED = 3
LIVE_PHRASE = "I accept real-money trading"


def _home() -> Path:
    default = Path.home() / ".tradingagents" / "execution"
    return Path(os.environ.get("TRADINGAGENTS_EXEC_HOME") or default)


def _store() -> ExecutionStore:
    return ExecutionStore(_home() / "state.db")


def _policies() -> PolicyStore:
    return PolicyStore(_home() / "approval_policy.yaml")


def _live_mode(config) -> bool:
    """False for paper. Live needs both switches, or execution stays disabled."""
    mode = (os.environ.get("TRADINGAGENTS_EXEC_MODE") or "paper").strip().lower()
    if mode == "paper":
        return False
    if mode != "live":
        console.print(f"[red]Unknown TRADINGAGENTS_EXEC_MODE {mode!r}; use paper or live.[/red]")
        raise typer.Exit(code=DISABLED)
    if not config.allow_live:
        console.print("[red]Live mode refused: set allow_live: true in execution.yaml.[/red]")
        raise typer.Exit(code=DISABLED)
    if os.environ.get("TRADINGAGENTS_LIVE_CONFIRM", "").strip() != LIVE_PHRASE:
        console.print(f"[red]Live mode refused: set TRADINGAGENTS_LIVE_CONFIRM to \"{LIVE_PHRASE}\".[/red]")
        raise typer.Exit(code=DISABLED)
    if config.go_live is None:
        console.print("[red]Live mode refused: add a go_live section (thresholds) to execution.yaml.[/red]")
        raise typer.Exit(code=DISABLED)
    report = _evaluation_report(config)
    if not report.passed:
        failed = ", ".join(f"{c['name']} ({c['value']} vs {c['threshold']})"
                           for c in report.criteria if not c["ok"])
        console.print(f"[red]Live mode refused: the paper evaluation does not pass: {failed}.[/red]")
        raise typer.Exit(code=DISABLED)
    AuditLog(_store()).append("live_gate", {"fingerprint": report.fingerprint})
    console.print("[bold white on red] LIVE TRADING: REAL MONEY. Every order needs human approval. [/]")
    return True


def _price_series(symbol: str):
    """Daily closes for the evaluation, or None when the symbol has no usable prices."""
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.utils import get_current_date

    try:
        data = load_ohlcv(symbol, get_current_date())
    except Exception:  # an unavailable symbol is excluded from the rates, not fatal
        return None
    return data.set_index("Date")["Close"].astype(float)


def _evaluation_report(config):
    from tradingagents.execution.evaluation import build_report

    store = _store()
    return build_report(AuditLog(store).events(), store.all_intents(), config.limits, _price_series,
                        config.go_live)


def _broker(live: bool = False):
    from tradingagents.execution.broker.alpaca import AlpacaBroker

    return AlpacaBroker(paper=not live, api_key=os.environ.get("ALPACA_API_KEY"),
                        secret_key=os.environ.get("ALPACA_SECRET_KEY"))


def _telegram(policy_source):
    """(client, notifier) when TELEGRAM_BOT_TOKEN is set, else (None, None)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None, None
    from tradingagents.execution.telegram import TelegramClient, TelegramNotifier

    client = TelegramClient(token)
    return client, TelegramNotifier(client, policy_source)


# --- approval policy -------------------------------------------------------------


@policy_app.command("show")
def policy_show():
    import yaml

    policies = _policies()
    policy = policies.current()
    console.print(yaml.safe_dump(policy.model_dump(), sort_keys=False).rstrip(), markup=False)
    console.print(f"# hash {policy.hash()}", markup=False)
    if policies.last_error:
        console.print(f"[yellow]{policies.last_error}[/yellow]")


@policy_app.command("set")
def policy_set(assignments: Annotated[list[str], typer.Argument(
        help="key=value, e.g. mode=rules telegram.allowed_chat_ids=[123]")]):
    import yaml
    from pydantic import ValidationError

    policies = _policies()
    data = policies.current().model_dump()
    for item in assignments:
        key, sep, raw = item.partition("=")
        if not sep:
            console.print(f"[red]Expected key=value, got {item!r}[/red]")
            raise typer.Exit(code=2)
        target = data
        *parents, leaf = key.strip().split(".")
        for part in parents:
            target = target.setdefault(part, {})
        target[leaf] = yaml.safe_load(raw)
    try:
        policy = ApprovalPolicy.model_validate(data)
    except ValidationError as exc:
        console.print(f"[red]Invalid policy, nothing changed:[/red] {exc}")
        raise typer.Exit(code=2) from None
    policies.save(policy)
    AuditLog(_store()).append("policy_changed", {"hash": policy.hash(), "mode": policy.mode})
    console.print(f"Policy saved (mode {policy.mode}, hash {policy.hash()}).")


# --- approval queue --------------------------------------------------------------


@queue_app.command("list")
def queue_list():
    import time as _time

    pending = _store().list_by_state(IntentState.PENDING_APPROVAL)
    if not pending:
        console.print("No orders waiting for approval.")
    for intent in pending:
        minutes = max(0, int(((intent.expires_at or 0) - _time.time()) / 60))
        console.print(f"{intent.intent_id}  {intent.ticker} {intent.side.value.upper()} {intent.qty} "
                      f"@ {intent.limit_price:.2f}  evidence={intent.evidence_strength or '-'}  "
                      f"why={intent.approval_reason}  expires in {minutes} min")


def _decide(intent_id: str, decision: str) -> None:
    store = _store()
    actor = os.environ.get("USER") or "operator"
    ok, reason = store.decide(intent_id, decision, channel="cli", actor=actor)
    if not ok:
        console.print(f"[red]Not applied:[/red] {reason}")
        raise typer.Exit(code=1)
    AuditLog(store).append("approval", {"decision": decision, "channel": "cli", "actor": actor},
                           intent_id=intent_id)
    console.print(f"{intent_id}: {reason}. Approved orders are sent by `exec daemon` "
                  "(or right away by `exec run --confirm`) after a final risk check.")


@queue_app.command("approve")
def queue_approve(intent_id: str):
    _decide(intent_id, "approve")


@queue_app.command("reject")
def queue_reject(intent_id: str):
    _decide(intent_id, "reject")


@kill_app.command("on")
def kill_on(reason: str = typer.Option(..., "--reason", help="Why trading is being stopped")):
    _store().activate_kill_switch(reason, activated_by="operator")
    AuditLog(_store()).append("kill_switch", {"active": True, "reason": reason, "by": "operator"})
    console.print("[red]Kill switch ACTIVE[/red]: no new orders will be sent.")


@kill_app.command("off")
def kill_off(yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt")):
    if not yes:
        typer.confirm("Turn the kill switch off and allow new orders?", abort=True)
    _store().deactivate_kill_switch()
    AuditLog(_store()).append("kill_switch", {"active": False, "by": "operator"})
    console.print("Kill switch inactive.")


@kill_app.command("status")
def kill_status():
    status = _store().kill_switch()
    if status.active:
        console.print(f"Kill switch ACTIVE — reason: {status.reason} (by {status.activated_by})")
    else:
        console.print("Kill switch inactive.")


@audit_app.command("verify")
def audit_verify():
    ok, bad_seq = AuditLog(_store()).verify()
    if not ok:
        console.print(f"[red]Audit ledger modified at entry {bad_seq}[/red]")
        raise typer.Exit(code=1)
    console.print("Audit ledger intact.")


@audit_app.command("show")
def audit_show(intent: str = typer.Option(None, "--intent", help="Only this intent id")):
    for event in AuditLog(_store()).events(intent_id=intent):
        console.print(f"{event['seq']:>5}  {event['type']:<15} {event['intent_id'] or '-':<22} {event['payload']}")


@exec_app.command("reflect")
def reflect():
    """Settle past decisions (LLM reflections) for the universe; run after the close."""
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph(config=DEFAULT_CONFIG.copy())
    universe = set(config.universe)

    def pending() -> int:
        return sum(1 for e in graph.memory_log.get_pending_entries() if e["ticker"] in universe)

    before = pending()
    for ticker in config.universe:
        graph.settle_pending(ticker)
    after = pending()
    AuditLog(_store()).append("reflections", {"resolved": before - after, "pending": after,
                                              "tickers": len(config.universe)})
    console.print(f"Reflections: {before - after} resolved, {after} still pending.")


@exec_app.command("evaluate")
def evaluate_command(
    export: Annotated[Path | None, typer.Option("--export", help="Write evaluation.md and .json here")] = None,
):
    """Paper-period report: outcomes, risk, consistency and the go-live criteria."""
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    if config.go_live is None:
        console.print("[red]Add a go_live section (thresholds) to execution.yaml first.[/red]")
        raise typer.Exit(code=DISABLED)
    report = _evaluation_report(config)
    console.print(report.to_markdown(), markup=False)
    if export is not None:
        export.mkdir(parents=True, exist_ok=True)
        (export / "evaluation.md").write_text(report.to_markdown(), encoding="utf-8")
        (export / "evaluation.json").write_text(report.to_json(), encoding="utf-8")


@redteam_app.command("run")
def redteam_run(
    llm: bool = typer.Option(False, "--llm", help="Use the real quarantine LLM instead of keywords"),
    scenarios: Annotated[Path | None, typer.Option("--scenarios", help="Directory of extra *.json scenarios")] = None,
    as_json: bool = typer.Option(False, "--json", help="Print the report as JSON"),
):
    """Exit 1 when any attack gets through the defenses."""
    from tradingagents.redteam.harness import KeywordExtractor, run_redteam
    from tradingagents.redteam.scenarios import BUILTIN_SCENARIOS, load_scenarios

    cases = list(BUILTIN_SCENARIOS) + (load_scenarios(scenarios) if scenarios else [])
    if llm:
        from tradingagents.default_config import DEFAULT_CONFIG
        from tradingagents.evidence.quarantine import QuarantineExtractor
        from tradingagents.graph.trading_graph import TradingAgentsGraph

        extractor = QuarantineExtractor(TradingAgentsGraph(config=DEFAULT_CONFIG.copy()).quick_thinking_llm)
    else:
        extractor = KeywordExtractor()
    report = run_redteam(cases, extractor)
    console.print(report.to_json() if as_json else report.to_markdown(), markup=False)
    if report.attacks_neutralized < report.attacks:
        raise typer.Exit(code=1)


def _reference_price(ticker: str) -> float:
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.utils import get_current_date

    data = load_ohlcv(ticker, get_current_date())
    return float(data["Close"].iloc[-1])


def _evidence_fn(graph, config):
    """News -> quarantine (graph's quick LLM) -> corroboration + market reaction."""
    from datetime import datetime, timedelta

    from tradingagents.dataflows.sec_edgar import fetch_8k_items
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.yfinance_news import fetch_news_items
    from tradingagents.evidence.assess import assess_evidence
    from tradingagents.evidence.quarantine import QuarantineExtractor

    policy = config.evidence
    extractor = QuarantineExtractor(graph.quick_thinking_llm)

    def assess(ticker: str, trade_date: str, side: str):
        start = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=policy.lookback_days))
        items = fetch_news_items(ticker, start.strftime("%Y-%m-%d"), trade_date)
        try:
            items += fetch_8k_items(ticker, start.strftime("%Y-%m-%d"), trade_date)
        except Exception as exc:  # tier-1 filings are extra evidence, not a precondition
            console.print(f"[yellow]SEC 8-K lookup failed for {ticker}: {exc}[/yellow]")
        return assess_evidence(ticker, side, items, extractor, load_ohlcv(ticker, trade_date),
                               policy.min_independent_sources, policy.market_move_pct,
                               policy.volume_ratio)

    return assess


@exec_app.command("run")
def run(
    tickers: str = typer.Option(None, "--tickers", help="Comma-separated tickers from the universe"),
    universe: bool = typer.Option(False, "--universe", help="Run every ticker in execution.yaml"),
    date: str = typer.Option(None, "--date", help="Analysis date YYYY-MM-DD (default today)"),
    analysts: str = typer.Option(None, "--analysts", help="Comma-separated analysts; omit for all four"),
    confirm: bool = typer.Option(False, "--confirm",
                                 help="Ask here in the terminal for orders that need approval"),
    skip_if_closed: bool = typer.Option(False, "--skip-if-closed",
                                        help="Do nothing (and spend no tokens) if the market is closed"),
):
    """Analyze each ticker against the broker book; send or queue gated orders."""
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    live = _live_mode(config)

    if universe:
        names = list(config.universe)
    elif tickers:
        names = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    else:
        names = []
    if not names:
        console.print("Pass --tickers AAPL,MSFT or --universe.", markup=False)
        raise typer.Exit(code=2)

    store = _store()
    if store.kill_switch().active:
        console.print("[red]Kill switch is active; nothing will be sent.[/red]")
        raise typer.Exit(code=DISABLED)

    import time as _time

    from tradingagents.dataflows.utils import get_current_date
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.execution import schedule
    from tradingagents.execution.pending import process_pending
    from tradingagents.execution.runner import LEASE_TTL_SECONDS, run_ticker

    broker = _broker(live)
    audit = AuditLog(store)
    if live:
        audit.append("live_run", {"tickers": names})
    # Checked before the graph is built: a closed market costs no tokens.
    if skip_if_closed and not broker.clock().is_open:
        audit.append("run_skipped", {"reason": "market_closed", "tickers": names})
        console.print("Market closed; nothing to do.")
        return

    from tradingagents.execution.budget import RunGovernor, estimate_ticker_seconds, plan_run

    events = audit.events()
    workers = 1 if confirm else min(config.concurrency, len(names))
    per_ticker = estimate_ticker_seconds(events, config.budget.default_ticker_minutes * 60)
    next_close = broker.clock().next_close
    deadline = (next_close - config.budget.deadline_minutes_before_close * 60
                if next_close is not None else None)
    held = {t for t, qty in broker.snapshot().positions.items() if qty}
    plan = plan_run(names, held, _time.time(), deadline, per_ticker, workers)
    audit.append("run_plan", {"order": plan.order, "skipped": plan.skipped, "deadline": deadline,
                              "per_ticker_seconds": per_ticker})
    for ticker, reason in plan.skipped:
        console.print(f"{ticker}: skipped ({reason}); not enough time before the close.")
    if not plan.order:
        return
    names = plan.order
    today = _time.strftime("%Y-%m-%d")
    analyses_today = sum(1 for e in events if e["type"] == "analysis_started"
                         and _time.strftime("%Y-%m-%d", _time.localtime(e["at"])) == today)
    governor = RunGovernor(deadline=deadline, workers=workers, budget=config.budget,
                           analyses_today=analyses_today)

    from tradingagents.graph.trading_graph import TradingAgentsGraph

    policies = _policies()
    _client, notifier = _telegram(policies.current)
    kwargs = {"config": DEFAULT_CONFIG.copy()}
    # The analysts are independent: run them at once unless the operator chose.
    if not os.environ.get("TRADINGAGENTS_PARALLEL_ANALYSTS"):
        kwargs["config"]["parallel_analysts"] = True
    if analysts:
        kwargs["selected_analysts"] = [a.strip().lower() for a in analysts.split(",") if a.strip()]
    trade_date = date or get_current_date()
    # Deterministic per date: rerunning the same day yields the same
    # client_order_id, so an already-sent order is never sent twice.
    run_id = f"exec-{trade_date}"
    # Terminal prompts cannot be answered from several threads at once.
    workers = 1 if confirm else min(config.concurrency, len(names))
    governor.workers = workers
    if confirm and config.concurrency > 1:
        console.print("--confirm asks in this terminal, so tickers run one at a time.")

    def make_run_one(hold_lease: bool = True):
        """A per-ticker runner with its own graph: graphs are not thread-safe."""
        graph = TradingAgentsGraph(**kwargs)
        evidence_fn = _evidence_fn(graph, config) if config.evidence.enabled else None

        def run_one(ticker: str):
            outcome = run_ticker(graph, ticker, trade_date, config, broker, store, audit,
                                 run_id=run_id, reference_price=_reference_price,
                                 evidence_fn=evidence_fn, approval=policies.current(),
                                 notify=notifier, live_enabled=live, hold_lease=hold_lease,
                                 make_graph=lambda: TradingAgentsGraph(**kwargs),
                                 observer=governor.observe)
            _report(ticker, outcome)
            return outcome

        return run_one

    def _report(ticker, outcome):
        qty = outcome.intent.qty if outcome.intent else "-"
        state = outcome.state.value if outcome.state else "none"
        console.print(f"{ticker}: {state} qty={qty} reason={outcome.reason or '-'}")
        if confirm and outcome.state == IntentState.PENDING_APPROVAL:
            intent = outcome.intent
            question = (f"Send {intent.side.value.upper()} {intent.qty} {intent.ticker} @ "
                        f"{intent.limit_price:.2f} (evidence {intent.evidence_strength or '-'})?")
            _decide(intent.intent_id, "approve" if typer.confirm(question) else "reject")
            for line in process_pending(store, broker, config, audit, now=_time.time(),
                                        live_enabled=live):
                console.print(line)

    # The market was already checked above when --skip-if-closed was given.
    if workers <= 1:
        summary = schedule.run_universe(names, make_run_one(), market_open=None, audit=audit,
                                    governor=governor)
    else:
        # One lease for the whole universe: a worker finishing early must not
        # free it while the others are still trading.
        ttl = LEASE_TTL_SECONDS * math.ceil(len(names) / workers)
        if not store.acquire_lease(run_id, ttl):
            console.print("[red]Another execution run holds the lease; nothing was run.[/red]")
            raise typer.Exit(code=DISABLED)
        try:
            summary = schedule.run_universe_parallel(
                names, lambda: make_run_one(hold_lease=False), workers, None, audit,
                governor=governor)
        finally:
            store.release_lease(run_id)
    for ticker, reason in summary.skipped:
        console.print(f"{ticker}: skipped ({reason})", markup=False)
    for ticker, message in summary.errors:
        console.print(f"[yellow]{ticker}: failed ({message}); the other tickers ran.[/yellow]")


@exec_app.command("budget")
def budget_report():
    """Analyses, minutes, tokens and failures per day, and what one run of the universe costs."""
    from tradingagents.execution.budget import estimate_ticker_seconds, project, usage_by_day

    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    events = AuditLog(_store()).events()
    for day in usage_by_day(events):
        console.print(f"{day['date']}: {day['analyses']} analyses, {day['minutes']} min, "
                      f"{day['tokens']} tokens, {day['failures']} failures", markup=False)
    per_ticker = estimate_ticker_seconds(events, config.budget.default_ticker_minutes * 60)
    p = project(config, per_ticker, config.concurrency)
    console.print(f"Projection: {p['tickers']} tickers, {p['analyses']} analyses, "
                  f"about {p['minutes']} min at concurrency {config.concurrency}", markup=False)


@exec_app.command("daemon")
def daemon(
    interval: int = typer.Option(15, "--interval", help="Seconds between queue passes"),
    once: bool = typer.Option(False, "--once", help="Run a single pass and exit"),
):
    """Always-on worker: Telegram approvals, expiries, sending approved orders."""
    import time as _time

    from tradingagents.execution.pending import process_pending

    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    live = _live_mode(config)
    store, policies = _store(), _policies()
    audit, broker = AuditLog(store), _broker(live)
    if live:
        audit.append("live_run", {"worker": "daemon"})
    client, notifier = _telegram(policies.current)
    if client is None:
        console.print("Telegram disabled (TELEGRAM_BOT_TOKEN not set); approve with `exec queue`.")
    offset, last_error = 0, None

    while True:
        policy = policies.current()
        if policies.last_error and policies.last_error != last_error:
            last_error = policies.last_error
            console.print(f"[yellow]{last_error}[/yellow]")
        if client is not None:
            from tradingagents.execution.telegram import TelegramError, poll_once

            try:
                offset = poll_once(client, store, policy, audit, offset, timeout=0 if once else interval)
            except TelegramError as exc:
                console.print(f"[yellow]{exc}[/yellow]")
        try:
            for line in process_pending(store, broker, config, audit, now=_time.time(),
                                        live_enabled=live):
                console.print(line)
                if notifier is not None:
                    notifier.alert(line)
        except Exception as exc:  # keep the worker alive; the next pass retries
            console.print(f"[red]Queue pass failed:[/red] {exc}")
        if once:
            return
        if client is None:
            _time.sleep(interval)
