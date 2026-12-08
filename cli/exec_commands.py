"""`tradingagents exec`: run analyses into the broker (paper by default), kill switch, audit.

Exit codes: 0 ok, 2 bad arguments, 3 execution disabled (config, mode, kill switch).
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, time as day_time, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from rich.console import Console

from cli.supervisor_commands import supervisor_app
from tradingagents.execution.approval import ApprovalPolicy, PolicyStore
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionDisabled, load_execution_config
from tradingagents.execution.live_authorization import (
    LIVE_CONFIRMATION_PHRASE,
    LiveAuthorizationError,
    build_live_evaluation_report,
    market_price_series,
    require_live_authorization,
)
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore

console = Console()
exec_app = typer.Typer(
    help="Order execution behind the deterministic risk gate (paper by default)."
)
kill_app = typer.Typer(help="Kill switch: block every new order until an operator turns it off.")
audit_app = typer.Typer(help="Inspect and verify the hash-chained audit ledger.")
policy_app = typer.Typer(
    help="Approval policy: which orders wait for a human (applies without restart)."
)
queue_app = typer.Typer(help="Orders waiting for approval.")
redteam_app = typer.Typer(help="Adversarial bench: replay news attacks against the defenses.")
exec_app.add_typer(kill_app, name="kill")
exec_app.add_typer(audit_app, name="audit")
exec_app.add_typer(policy_app, name="policy")
exec_app.add_typer(queue_app, name="queue")
exec_app.add_typer(redteam_app, name="redteam")
exec_app.add_typer(supervisor_app, name="supervisor")

DISABLED = 3
LIVE_PHRASE = LIVE_CONFIRMATION_PHRASE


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
    from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker

    try:
        receipt = require_live_authorization(
            config,
            mode=mode,
            confirmation=os.environ.get("TRADINGAGENTS_LIVE_CONFIRM", "").strip(),
            capabilities=lambda: TradeRepublicBroker().capabilities(),
            evaluation_report=lambda: _evaluation_report(config),
            kill_switch_active=lambda: _store().kill_switch().active,
        )
    except LiveAuthorizationError as exc:
        messages = {
            "not_live_mode": f"Unknown TRADINGAGENTS_EXEC_MODE {mode!r}; use paper or live.",
            "live_disabled": "set allow_live: true in execution.yaml.",
            "confirmation_required": f'set TRADINGAGENTS_LIVE_CONFIRM to "{LIVE_PHRASE}".',
            "kill_switch_active": "the kill switch is active.",
            "protection_policy_required": "protection_policy_required.",
            "go_live_criteria_required": "add a go_live section (thresholds) to execution.yaml.",
            "protection_capability_unsupported": "protection_capability_unsupported.",
            "evaluation_failed": "the paper evaluation does not pass.",
            "evaluation_unavailable": "the paper evaluation is unavailable or its audit chain is invalid.",
        }
        message = messages.get(exc.code, exc.code)
        if exc.details:
            message = f"{message}: {exc.details}"
        console.print(f"[red]Live mode refused: {message}[/red]")
        raise typer.Exit(code=DISABLED) from None
    AuditLog(_store()).append("live_gate", {
        "fingerprint": receipt.evaluation_fingerprint,
        "protection_mode": receipt.protection_mode,
        "checked_at": receipt.checked_at,
    })
    console.print(
        "[bold white on red] LIVE TRADING: REAL MONEY. Every order needs human approval. [/]"
    )
    return True


def _maintenance_live_mode(config) -> bool:
    """Maintenance cannot open exposure; require live authorization, not entry readiness."""
    mode = (os.environ.get("TRADINGAGENTS_EXEC_MODE") or "paper").strip().lower()
    if mode == "paper":
        return False
    if mode != "live" or not config.allow_live:
        console.print(
            "[red]Live maintenance refused: enable allow_live and select a known mode.[/red]"
        )
        raise typer.Exit(code=DISABLED)
    if os.environ.get("TRADINGAGENTS_LIVE_CONFIRM", "").strip() != LIVE_PHRASE:
        console.print(
            "[red]Live maintenance refused: TRADINGAGENTS_LIVE_CONFIRM is required.[/red]"
        )
        raise typer.Exit(code=DISABLED)
    return True


def _price_series(symbol: str):
    """Compatibility wrapper around the shared market-price source."""
    return market_price_series(symbol)


def _evaluation_report(config):
    store = _store()
    return build_live_evaluation_report(config, store, _price_series)


def _broker(live: bool = False):
    if live:
        from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker

        return TradeRepublicBroker(phone=os.environ.get("TRADINGAGENTS_TR_PHONE"))
    from tradingagents.execution.broker.fake import FakeBroker

    try:
        paper_cash = float(os.environ.get("TRADINGAGENTS_PAPER_CASH", "100000"))
    except ValueError:
        raise ExecutionDisabled("TRADINGAGENTS_PAPER_CASH must be a positive number") from None
    if not math.isfinite(paper_cash) or paper_cash <= 0:
        raise ExecutionDisabled("TRADINGAGENTS_PAPER_CASH must be a positive number")
    return FakeBroker(cash=paper_cash, equity=paper_cash, mode="paper")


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
def policy_set(
    assignments: Annotated[
        list[str], typer.Argument(help="key=value, e.g. mode=rules telegram.allowed_chat_ids=[123]")
    ],
):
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
        console.print(
            f"{intent.intent_id}  {intent.ticker} {intent.side.value.upper()} {intent.qty} "
            f"@ {intent.limit_price:.2f}  evidence={intent.evidence_strength or '-'}  "
            f"why={intent.approval_reason}  expires in {minutes} min"
        )


def _decide(intent_id: str, decision: str) -> None:
    store = _store()
    actor = os.environ.get("USER") or "operator"
    ok, reason = store.decide(intent_id, decision, channel="cli", actor=actor)
    if not ok:
        console.print(f"[red]Not applied:[/red] {reason}")
        raise typer.Exit(code=1)
    AuditLog(store).append(
        "approval", {"decision": decision, "channel": "cli", "actor": actor}, intent_id=intent_id
    )
    console.print(
        f"{intent_id}: {reason}. Approved orders are sent by `exec daemon` "
        "(or right away by `exec run --confirm`) after a final risk check."
    )


@queue_app.command("approve")
def queue_approve(intent_id: str):
    _decide(intent_id, "approve")


@queue_app.command("reject")
def queue_reject(intent_id: str):
    _decide(intent_id, "reject")


@queue_app.command("cancellations")
def queue_cancellations():
    """List exact Trade Republic cancellations waiting for owner approval."""
    from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

    service = TradeRepublicService()
    pending = [
        service.public_cancellation_request(item)
        for item in _store().list_active_cancellation_requests()
    ]
    console.print(json.dumps(pending, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


def _decide_cancellation(request_id: str, decision: str) -> None:
    from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

    store = _store()
    actor = os.environ.get("USER") or "operator"
    ok, reason = store.decide_cancellation_request(
        request_id, decision, channel="cli", actor=actor,
    )
    if not ok:
        console.print(f"[red]Not applied:[/red] {reason}")
        raise typer.Exit(code=1)
    AuditLog(store).append("cancellation_approval", {
        "decision": decision, "channel": "cli", "actor": actor,
    }, intent_id=request_id)
    if decision == "approve":
        result = TradeRepublicService(store=store, audit=AuditLog(store)).dispatch_cancel_request(
            request_id
        )
        console.print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2), markup=False)
    else:
        console.print(f"{request_id}: rejected; the broker order was not canceled.")


@queue_app.command("cancel-approve")
def queue_cancel_approve(request_id: str):
    """Approve and dispatch one staged cancellation after a status recheck."""
    _decide_cancellation(request_id, "approve")


@queue_app.command("cancel-reject")
def queue_cancel_reject(request_id: str):
    """Reject one staged cancellation without contacting the broker."""
    _decide_cancellation(request_id, "reject")


@queue_app.command("cancel-status")
def queue_cancel_status(request_id: str):
    """Reconcile a cancellation's broker state without sending another cancel."""
    from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

    try:
        result = TradeRepublicService(store=_store()).reconcile_cancel_request(request_id)
    except Exception as exc:
        console.print(f"Cancellation status unavailable ({type(exc).__name__}).", markup=False)
        raise typer.Exit(code=1) from None
    console.print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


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
        console.print(
            f"{event['seq']:>5}  {event['type']:<15} {event['intent_id'] or '-':<22} {event['payload']}"
        )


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
    AuditLog(_store()).append(
        "reflections",
        {"resolved": before - after, "pending": after, "tickers": len(config.universe)},
    )
    console.print(f"Reflections: {before - after} resolved, {after} still pending.")


@exec_app.command("evaluate")
def evaluate_command(
    export: Annotated[
        Path | None, typer.Option("--export", help="Write evaluation.md and .json here")
    ] = None,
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
    try:
        report = _evaluation_report(config)
    except ExecutionDisabled as exc:
        console.print(f"[red]Evaluation refused:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    console.print(report.to_markdown(), markup=False)
    if export is not None:
        export.mkdir(parents=True, exist_ok=True)
        (export / "evaluation.md").write_text(report.to_markdown(), encoding="utf-8")
        (export / "evaluation.json").write_text(report.to_json(), encoding="utf-8")


@redteam_app.command("run")
def redteam_run(
    llm: bool = typer.Option(
        False, "--llm", help="Use the real quarantine LLM instead of keywords"
    ),
    scenarios: Annotated[
        Path | None, typer.Option("--scenarios", help="Directory of extra *.json scenarios")
    ] = None,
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

        extractor = QuarantineExtractor(
            TradingAgentsGraph(config=DEFAULT_CONFIG.copy()).quick_thinking_llm
        )
    else:
        extractor = KeywordExtractor()
    report = run_redteam(cases, extractor)
    console.print(report.to_json() if as_json else report.to_markdown(), markup=False)
    if report.attacks_neutralized < report.attacks:
        raise typer.Exit(code=1)


def _reference_price(ticker: str, trade_date: str | None = None) -> float:
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.utils import get_current_date

    data = load_ohlcv(ticker, trade_date or get_current_date())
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
        start = datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=policy.lookback_days)
        items = fetch_news_items(ticker, start.strftime("%Y-%m-%d"), trade_date)
        try:
            items += fetch_8k_items(ticker, start.strftime("%Y-%m-%d"), trade_date)
        except Exception as exc:  # tier-1 filings are extra evidence, not a precondition
            console.print(f"[yellow]SEC 8-K lookup failed for {ticker}: {exc}[/yellow]")
        return assess_evidence(
            ticker,
            side,
            items,
            extractor,
            load_ohlcv(ticker, trade_date),
            policy.min_independent_sources,
            policy.market_move_pct,
            policy.volume_ratio,
        )

    return assess


def _make_ticker_executor(config, broker, store, audit, policies, notifier, live,
                          trade_date, run_id, graph_kwargs, *, hold_lease,
                          observer=None, analysis_stop=None, origin="daily", job_id=None,
                          reference_price=None):
    """Build the shared per-ticker route used by daily and event analyses."""
    from tradingagents.execution.runner import run_ticker
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph(**graph_kwargs)
    evidence_fn = _evidence_fn(graph, config) if config.evidence.enabled else None
    reference = reference_price or (lambda ticker: _reference_price(ticker, trade_date))

    def run_one(ticker):
        return run_ticker(
            graph, ticker, trade_date, config, broker, store, audit,
            run_id=run_id,
            reference_price=reference,
            evidence_fn=evidence_fn,
            approval=policies.current() if policies is not None else None,
            notify=notifier,
            live_enabled=live,
            hold_lease=hold_lease,
            make_graph=lambda: TradingAgentsGraph(**graph_kwargs),
            observer=observer,
            analysis_stop=analysis_stop,
            origin=origin,
            job_id=job_id,
        )

    return run_one, graph


def _graph_kwargs(analysts=None):
    from tradingagents.default_config import DEFAULT_CONFIG

    kwargs = {"config": DEFAULT_CONFIG.copy()}
    if not os.environ.get("TRADINGAGENTS_PARALLEL_ANALYSTS"):
        kwargs["config"]["parallel_analysts"] = True
    if analysts:
        kwargs["selected_analysts"] = [
            analyst.strip().lower() for analyst in analysts.split(",") if analyst.strip()
        ]
    return kwargs


_NEW_YORK = ZoneInfo("America/New_York")


def _next_new_york_session_start(now: float) -> float:
    next_date = datetime.fromtimestamp(now, _NEW_YORK).date() + timedelta(days=1)
    return datetime.combine(next_date, day_time.min, tzinfo=_NEW_YORK).timestamp()


def _dispatch_event_job(config, broker, store, audit, policies, notifier, live,
                        now: float | None = None) -> str:
    """Claim and run one queued event through the same per-ticker executor."""
    from tradingagents.execution.budget import (
        estimate_ticker_seconds,
        new_york_session_date,
        plan_run,
    )
    from tradingagents.execution.reanalysis import admit_event_job
    from tradingagents.execution.runner import LEASE_TTL_SECONDS, _close_graph

    event_policy = config.watch.event_reanalysis if config.watch is not None else None
    if event_policy is None or not event_policy.enabled:
        return "disabled"
    observed_at = time.time() if now is None else float(now)
    session_date = new_york_session_date(observed_at)
    run_id = f"exec-{session_date}"
    clock = broker.clock()
    if not clock.is_open:
        return "market_closed"
    initial = broker.snapshot()
    if not initial.market_open:
        return "market_closed"

    with store.run_lease(f"exec-session-{session_date}", LEASE_TTL_SECONDS) as acquired:
        if not acquired:
            return "lease_held"
        # Re-read after serializing with daily execution; the event must still
        # refer to a current holding in the same broker account.
        clock = broker.clock()
        snapshot = broker.snapshot()
        if not clock.is_open or not snapshot.market_open:
            return "market_closed"
        account_key, mode = snapshot.account_key, snapshot.account_mode
        if not isinstance(account_key, str) or not account_key.strip():
            return "account_identity_missing"
        if mode not in {"paper", "live"}:
            return "account_mode_invalid"
        events = audit.events()
        workers = max(1, min(config.concurrency, len(config.universe)))
        per_ticker = estimate_ticker_seconds(
            events, config.budget.default_ticker_minutes * 60,
        )
        deadline = (clock.next_close - config.budget.deadline_minutes_before_close * 60
                    if clock.next_close is not None else None)
        held = {ticker for ticker, quantity in snapshot.positions.items() if quantity}
        daily_plan = plan_run(
            list(config.universe), held, observed_at, deadline, per_ticker, workers,
        )
        claim = store.claim_reanalysis(
            account_key, mode, now=observed_at, lease_seconds=LEASE_TTL_SECONDS,
            execution_session_date=session_date, trade_date=session_date,
        )
        if claim is None:
            return "no_job"
        if claim["ticker"] not in config.universe or snapshot.positions.get(claim["ticker"], 0) <= 0:
            store.complete_reanalysis(
                claim["job_id"], claim["claim_id"], result="skipped",
                at=observed_at, intent_id=None, reason="position_no_longer_held",
            )
            audit.append("event_reanalysis_finished", {
                "account_key": account_key, "mode": mode, "job_id": claim["job_id"],
                "ticker": claim["ticker"], "run_id": run_id,
                "trigger_ids": claim["trigger_ids"], "result": "position_no_longer_held",
                "finished_at": observed_at,
            })
            return "completed"
        ticker_plan = plan_run(
            [claim["ticker"]], {claim["ticker"]}, observed_at, deadline, per_ticker, 1,
        )
        if claim["ticker"] not in ticker_plan.order:
            retry_at = _next_new_york_session_start(observed_at)
            store.defer_reanalysis(
                claim["job_id"], claim["claim_id"], reason="no_time", not_before=retry_at,
            )
            audit.append("event_reanalysis_deferred", {
                "job_id": claim["job_id"], "ticker": claim["ticker"],
                "session_date": session_date, "reason": "no_time",
                "not_before": retry_at,
            })
            return "deferred"

        admitted, reason, reserve = admit_event_job(
            config, store, audit, account_key=account_key, mode=mode,
            session_date=session_date, run_id=run_id, plan_order=daily_plan.order,
            now=observed_at, notify=notifier.alert if notifier is not None else None,
        )
        if not admitted:
            retry_at = _next_new_york_session_start(observed_at)
            store.defer_reanalysis(
                claim["job_id"], claim["claim_id"],
                reason=reason or "daily_cap", not_before=retry_at,
            )
            audit.append("event_reanalysis_deferred", {
                "job_id": claim["job_id"], "ticker": claim["ticker"],
                "session_date": session_date, "reason": reason or "daily_cap",
                "reserved_analyses": reserve, "not_before": retry_at,
            })
            return "deferred"

        latest = store.get_reanalysis_job(claim["job_id"])
        trigger_ids = latest["trigger_ids"] if latest else claim["trigger_ids"]
        started_at = time.time() if now is None else float(now)
        if not store.mark_reanalysis_started(
                claim["job_id"], claim["claim_id"], at=started_at):
            audit.append("event_reanalysis_claim_lost", {
                "job_id": claim["job_id"], "ticker": claim["ticker"],
                "run_id": run_id, "finished_at": started_at,
                "renewal_failed": False,
            })
            return "claim_lost"
        audit.append("event_reanalysis_started", {
            "account_key": account_key, "mode": mode, "job_id": claim["job_id"],
            "ticker": claim["ticker"], "run_id": run_id,
            "execution_session_date": session_date, "session_date": session_date,
            "trade_date": session_date, "trigger_ids": trigger_ids,
            "origin": "event", "started_at": started_at,
        })
        quota = threading.Event()

        def observe(error):
            if error == "OpenCodeGoQuotaError" and not quota.is_set():
                quota.set()
                audit.append("quota_stop", {
                    "reason": "quota", "run_id": run_id, "origin": "event",
                    "job_id": claim["job_id"], "session_date": session_date,
                })
                if notifier is not None:
                    try:
                        notifier.alert("Provider quota exhausted; event analyses have stopped.")
                    except Exception:
                        audit.append("quota_notification_failed", {
                            "run_id": run_id, "origin": "event",
                            "job_id": claim["job_id"],
                        })

        claim_heartbeat_stop = threading.Event()
        claim_lost = threading.Event()

        def renew_claim():
            while not claim_heartbeat_stop.wait(30):
                try:
                    renewed = store.renew_reanalysis_claim(
                        claim["job_id"], claim["claim_id"], now=time.time(),
                        lease_seconds=LEASE_TTL_SECONDS,
                    )
                except Exception:
                    renewed = False
                if not renewed:
                    claim_lost.set()
                    return

        heartbeat = threading.Thread(
            target=renew_claim, name="event-reanalysis-lease", daemon=True,
        )
        heartbeat.start()

        executor = graph = None
        final_state, intent_id, error_type = "failed", None, None
        try:
            executor, graph = _make_ticker_executor(
                config, broker, store, audit, policies, notifier, live,
                session_date, run_id, _graph_kwargs(), hold_lease=False,
                observer=observe, analysis_stop=quota.is_set, origin="event",
                job_id=claim["job_id"],
            )
            outcome = executor(claim["ticker"])
            intent_id = outcome.intent.intent_id if outcome.intent else None
            final_state = "completed"
            result = outcome.reason or (outcome.state.value if outcome.state else "no_action")
        except Exception as exc:
            error_type = type(exc).__name__
            result = "failed"
        finally:
            claim_heartbeat_stop.set()
            heartbeat.join(timeout=2)
            if graph is not None:
                _close_graph(graph)
        finished_at = time.time() if now is None else float(now)
        completed = store.complete_reanalysis(
            claim["job_id"], claim["claim_id"], result=final_state,
            at=finished_at, intent_id=intent_id,
            reason=error_type or (result if final_state == "skipped" else None),
        )
        if not completed:
            result = "claim_lost"
            audit.append("event_reanalysis_claim_lost", {
                "job_id": claim["job_id"], "ticker": claim["ticker"],
                "run_id": run_id, "finished_at": finished_at,
                "renewal_failed": claim_lost.is_set(),
            })
        latest = store.get_reanalysis_job(claim["job_id"])
        audit.append("event_reanalysis_finished", {
            "account_key": account_key, "mode": mode, "job_id": claim["job_id"],
            "ticker": claim["ticker"], "run_id": run_id,
            "trigger_ids": latest["trigger_ids"] if latest else trigger_ids,
            "result": result, "error_class": error_type,
            "finished_at": finished_at, "intent_id": intent_id,
        }, intent_id=intent_id)
        return "quota" if quota.is_set() else "completed"


@exec_app.command("run")
def run(
    tickers: str = typer.Option(
        None, "--tickers", help="Comma-separated tickers from the universe"
    ),
    universe: bool = typer.Option(False, "--universe", help="Run every ticker in execution.yaml"),
    date: str = typer.Option(None, "--date", help="Analysis date YYYY-MM-DD (default today)"),
    analysts: str = typer.Option(
        None, "--analysts", help="Comma-separated analysts; omit for all four"
    ),
    confirm: bool = typer.Option(
        False, "--confirm", help="Ask here in the terminal for orders that need approval"
    ),
    skip_if_closed: bool = typer.Option(
        False, "--skip-if-closed", help="Do nothing (and spend no tokens) if the market is closed"
    ),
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
    if store.kill_switch().active and (config.protection is None or not config.protection.enabled):
        console.print("[red]Kill switch is active; nothing will be sent.[/red]")
        raise typer.Exit(code=DISABLED)
    import time as _time

    from tradingagents.execution import schedule
    from tradingagents.execution.pending import process_pending
    from tradingagents.execution.runner import LEASE_TTL_SECONDS

    broker = _broker(live)
    audit = AuditLog(store)
    from tradingagents.execution.runner import _maintain_protection

    _maintain_protection(store, broker, config, audit, now=_time.time())
    if store.kill_switch().active:
        console.print("[red]Kill switch is active; nothing will be sent.[/red]")
        raise typer.Exit(code=DISABLED)
    if live:
        audit.append("live_run", {"tickers": names})
    # Checked before the graph is built: a closed market costs no tokens.
    if skip_if_closed and not broker.clock().is_open:
        audit.append("run_skipped", {"reason": "market_closed", "tickers": names})
        console.print("Market closed; nothing to do.")
        return

    from tradingagents.execution.budget import (
        RunGovernor,
        analyses_on_session,
        estimate_ticker_seconds,
        new_york_session_date,
        plan_run,
    )

    trade_date = date or new_york_session_date(_time.time())
    execution_session_date = new_york_session_date(_time.time())

    # Admission reads the audit while holding a unique renewable lease, including
    # sequential and parallel runs. Order identity remains deterministic below.
    with store.run_lease(f"exec-session-{execution_session_date}", LEASE_TTL_SECONDS) as acquired:
        if not acquired:
            console.print("[red]Another execution run holds the lease; nothing was run.[/red]")
            raise typer.Exit(code=DISABLED)
        events = audit.events()
        workers = 1 if confirm else min(config.concurrency, len(names))
        per_ticker = estimate_ticker_seconds(events, config.budget.default_ticker_minutes * 60)
        next_close = broker.clock().next_close
        deadline = (
            next_close - config.budget.deadline_minutes_before_close * 60
            if next_close is not None
            else None
        )
        held = {t for t, qty in broker.snapshot().positions.items() if qty}
        plan = plan_run(names, held, _time.time(), deadline, per_ticker, workers)
        audit.append(
            "run_plan",
            {
                "run_id": f"exec-{trade_date}",
                "trade_date": trade_date,
                "session_date": execution_session_date,
                "order": plan.order,
                "skipped": plan.skipped,
                "deadline": deadline,
                "per_ticker_seconds": per_ticker,
            },
        )
        for ticker, reason in plan.skipped:
            audit.append("ticker_skipped", {"ticker": ticker, "reason": reason})
            console.print(f"{ticker}: skipped ({reason}); not enough time before the close.")
        if not plan.order:
            return
        names = plan.order
        today = new_york_session_date(_time.time())
        analyses_today = analyses_on_session(events, today)
        governor = RunGovernor(
            deadline=deadline,
            workers=workers,
            budget=config.budget,
            analyses_today=analyses_today,
            runs_per_ticker=config.vote_runs,
        )

        policies = _policies()
        _client, notifier = _telegram(policies.current)
        kwargs = _graph_kwargs(analysts)
        # Deterministic per date: rerunning the same day yields the same
        # client_order_id, so an already-sent order is never sent twice.
        run_id = f"exec-{trade_date}"
        # Terminal prompts cannot be answered from several threads at once.
        workers = 1 if confirm else min(config.concurrency, len(names))
        governor.workers = workers
        if confirm and config.concurrency > 1:
            console.print("--confirm asks in this terminal, so tickers run one at a time.")

        owned_graphs = []
        quota_lock = threading.Lock()
        quota_notified = False

        def observe(error):
            nonlocal quota_notified
            governor.observe(error)
            if error != "OpenCodeGoQuotaError":
                return
            with quota_lock:
                if quota_notified:
                    return
                quota_notified = True
            audit.append("quota_stop", {
                "reason": "quota", "run_id": run_id, "session_date": today,
            })
            console.print("[red]Provider quota exhausted; no new analyses will start.[/red]")
            if notifier is not None:
                try:
                    notifier.alert("Provider quota exhausted; execution stopped starting analyses.")
                except Exception:
                    console.print(
                        "[yellow]Quota notification failed; stop remains active.[/yellow]"
                    )

        def make_run_one(hold_lease: bool = False):
            """A per-ticker runner with its own graph: graphs are not thread-safe."""
            execute, graph = _make_ticker_executor(
                config, broker, store, audit, policies, notifier, live,
                trade_date, run_id, kwargs, hold_lease=hold_lease,
                observer=observe, analysis_stop=governor.quota_exhausted,
            )
            owned_graphs.append(graph)

            def run_one(ticker: str):
                outcome = execute(ticker)
                _report(ticker, outcome)
                return outcome

            return run_one

        def _report(ticker, outcome):
            qty = outcome.intent.qty if outcome.intent else "-"
            state = outcome.state.value if outcome.state else "none"
            console.print(f"{ticker}: {state} qty={qty} reason={outcome.reason or '-'}")
            if confirm and outcome.state == IntentState.PENDING_APPROVAL:
                intent = outcome.intent
                question = (
                    f"Send {intent.side.value.upper()} {intent.qty} {intent.ticker} @ "
                    f"{intent.limit_price:.2f} (evidence {intent.evidence_strength or '-'})?"
                )
                _decide(intent.intent_id, "approve" if typer.confirm(question) else "reject")
                for line in process_pending(
                    store, broker, config, audit, now=_time.time(), live_enabled=live
                ):
                    console.print(line)

        # The run lease spans all tickers; per-worker graphs are closed on every exit.
        try:
            if workers <= 1:
                summary = schedule.run_universe(
                    names, make_run_one(), market_open=None, audit=audit, governor=governor
                )
            else:
                summary = schedule.run_universe_parallel(
                    names,
                    lambda: make_run_one(hold_lease=False),
                    workers,
                    None,
                    audit,
                    governor=governor,
                )
        finally:
            from tradingagents.execution.runner import _close_graph

            for graph in owned_graphs:
                _close_graph(graph)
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
        console.print(
            f"{day['date']}: {day['analyses']} analyses, {day['minutes']} min, "
            f"{day['tokens']} tokens, {day['failures']} failures",
            markup=False,
        )
    per_ticker = estimate_ticker_seconds(events, config.budget.default_ticker_minutes * 60)
    p = project(config, per_ticker, config.concurrency)
    console.print(
        f"Projection: {p['tickers']} tickers, {p['analyses']} analyses, "
        f"about {p['minutes']} min at concurrency {config.concurrency}",
        markup=False,
    )


@exec_app.command("protect")
def protect(
    once: bool = typer.Option(False, "--once", help="Perform one protection maintenance pass"),
):
    """Maintain broker stops for existing positions, including under the kill switch."""
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    if config.protection is None or not config.protection.enabled:
        console.print(
            "[red]protection_policy_required: enable an explicit protection policy.[/red]"
        )
        raise typer.Exit(code=DISABLED)
    if not once:
        console.print("Pass --once; use exec daemon for recurring maintenance.")
        raise typer.Exit(code=2)
    live = _maintenance_live_mode(config)
    store = _store()
    from tradingagents.execution.runner import _maintain_protection

    result = _maintain_protection(store, _broker(live), config, AuditLog(store))
    for action in result.actions:
        console.print(str(action), markup=False)
    if result.blocked:
        console.print(f"[red]New buys blocked:[/red] {result.reason}")
        raise typer.Exit(code=DISABLED)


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
    protection_enabled = config.protection is not None and config.protection.enabled
    cadence = config.protection.pass_interval_seconds if protection_enabled else interval
    next_due = _time.monotonic()
    watch_enabled = config.watch is not None and config.watch.enabled
    watch_interval = config.watch.interval_seconds if watch_enabled else None
    watch_next_due = _time.monotonic() if watch_enabled else None
    market_data = None
    if watch_enabled:
        from tradingagents.execution.market_data import MarketDataProvider, YFinanceVixAdapter

        market_data = MarketDataProvider(
            stocks=broker,
            vix=YFinanceVixAdapter() if config.watch.vix_high is not None else None,
        )
    from tradingagents.execution.runner import _maintain_protection

    event_reanalysis_enabled = (
        config.watch is not None
        and config.watch.event_reanalysis is not None
        and config.watch.event_reanalysis.enabled
    )
    event_worker = None
    if event_reanalysis_enabled:
        import atexit

        from tradingagents.execution.reanalysis import SerialReanalysisWorker

        def dispatch_event_job():
            result = _dispatch_event_job(
                config, broker, store, audit, policies, notifier, live,
            )
            if result not in {"completed", "no_job", "market_closed", "lease_held",
                              "deferred", "disabled"}:
                console.print(f"[yellow]Event reanalysis pass: {result}[/yellow]")
            return result == "completed"

        def event_worker_error(exc):
            console.print(f"[yellow]Event reanalysis worker failed: {type(exc).__name__}[/yellow]")

        event_worker = SerialReanalysisWorker(
            dispatch_event_job, once=once, on_error=event_worker_error,
        )
        event_worker.start()
        atexit.register(event_worker.shutdown, 5)

    while True:
        policy = policies.current()
        if watch_enabled and _time.monotonic() >= watch_next_due:
            started = _time.monotonic()
            lateness = started - watch_next_due
            if lateness > 0.01:
                audit.append(
                    "watch_pass_late",
                    {
                        "version": 1,
                        "lateness_seconds": lateness,
                        "pass_interval_seconds": watch_interval,
                    },
                )
            try:
                from tradingagents.execution.watch import run_watch_pass

                result = run_watch_pass(
                    config,
                    broker,
                    market_data,
                    store,
                    audit,
                    notify=notifier.alert if notifier is not None else None,
                    approval=policy,
                    live_enabled=live,
                )
                if result.status in {"failure", "skipped"}:
                    console.print(
                        f"[yellow]Watch pass {result.status}: {result.reason or '-'}[/yellow]"
                    )
            except Exception as exc:
                console.print(f"[red]Watch pass failed:[/red] {exc}")
            if event_worker is not None:
                event_worker.wake()
            watch_next_due += watch_interval
            if _time.monotonic() >= watch_next_due:
                audit.append(
                    "watch_pass_late",
                    {
                        "version": 1,
                        "lateness_seconds": _time.monotonic() - watch_next_due,
                        "pass_interval_seconds": watch_interval,
                        "reason": "watch_overrun",
                    },
                )
                watch_next_due = _time.monotonic() + watch_interval
        if protection_enabled and _time.monotonic() >= next_due:
            started = _time.monotonic()
            lateness = started - next_due
            if lateness > 0.01:
                audit.append(
                    "protection_pass_late",
                    {"version": 1, "lateness_seconds": lateness, "pass_interval_seconds": cadence},
                )
            try:
                _maintain_protection(
                    store,
                    broker,
                    config,
                    audit,
                    now=_time.time(),
                    notify=notifier.alert if notifier is not None else None,
                )
            except Exception as exc:
                console.print(f"[red]Protection pass failed:[/red] {exc}")
            # Advance from the scheduled deadline, keeping drift visible.
            next_due += cadence
            if _time.monotonic() >= next_due:
                audit.append(
                    "protection_pass_late",
                    {
                        "version": 1,
                        "lateness_seconds": _time.monotonic() - next_due,
                        "pass_interval_seconds": cadence,
                        "reason": "maintenance_overrun",
                    },
                )
                next_due = _time.monotonic() + cadence
        if policies.last_error and policies.last_error != last_error:
            last_error = policies.last_error
            console.print(f"[yellow]{last_error}[/yellow]")
        if client is not None:
            from tradingagents.execution.telegram import TelegramError, poll_once

            try:
                if once or protection_enabled:
                    poll_timeout = 0
                elif watch_enabled:
                    poll_timeout = max(0, int(min(interval, watch_next_due - _time.monotonic())))
                else:
                    poll_timeout = interval
                offset = poll_once(client, store, policy, audit, offset, timeout=poll_timeout)
            except TelegramError as exc:
                console.print(f"[yellow]{exc}[/yellow]")
        deadlines = []
        if protection_enabled:
            deadlines.append(next_due)
        if watch_enabled:
            deadlines.append(watch_next_due)
        work_deadline = min(deadlines) if deadlines else None
        try:
            for line in process_pending(
                store,
                broker,
                config,
                audit,
                now=_time.time(),
                live_enabled=live,
                maintain=not protection_enabled,
                deadline=work_deadline,
                monotonic=_time.monotonic,
            ):
                console.print(line)
                if notifier is not None:
                    notifier.alert(line)
        except Exception as exc:  # keep the worker alive; the next pass retries
            console.print(f"[red]Queue pass failed:[/red] {exc}")
        if once:
            if event_worker is not None:
                event_worker.wake()
                event_worker.join()
                event_worker.shutdown()
            return
        if protection_enabled:
            next_work = min(next_due, watch_next_due) if watch_enabled else next_due
            _time.sleep(max(0, min(interval, next_work - _time.monotonic())))
        elif watch_enabled:
            _time.sleep(max(0, min(interval, watch_next_due - _time.monotonic())))
        elif client is None:
            _time.sleep(interval)
