"""`tradingagents exec`: gate external decisions, manage orders, audit and recovery.

Exit codes: 0 ok, 2 bad arguments, 3 execution disabled (config, mode, kill switch).
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Annotated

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
    market_open_series,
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
drawdown_app = typer.Typer(
    help="Peak drawdown brake: inspect it, or reset the peak after a deliberate review."
)
audit_app = typer.Typer(help="Inspect and verify the hash-chained audit ledger.")
policy_app = typer.Typer(
    help="Approval policy: which orders wait for a human (applies without restart)."
)
queue_app = typer.Typer(help="Orders waiting for approval.")
redteam_app = typer.Typer(help="Adversarial bench: replay news attacks against the defenses.")
mandate_app = typer.Typer(help="Owner-controlled mandates for external operator clients.")
schedule_app = typer.Typer(help="Scheduled operator wake circuit-breaker state.")
shadow_app = typer.Typer(help="Owner approvals and one-pass dispatch for the isolated shadow ledger.")
exec_app.add_typer(kill_app, name="kill")
exec_app.add_typer(drawdown_app, name="drawdown")
exec_app.add_typer(audit_app, name="audit")
exec_app.add_typer(policy_app, name="policy")
exec_app.add_typer(queue_app, name="queue")
exec_app.add_typer(redteam_app, name="redteam")
exec_app.add_typer(supervisor_app, name="supervisor")
exec_app.add_typer(mandate_app, name="mandate")
exec_app.add_typer(schedule_app, name="schedule")
exec_app.add_typer(shadow_app, name="shadow")

DISABLED = 3
LIVE_PHRASE = LIVE_CONFIRMATION_PHRASE


@mandate_app.command("set")
def mandate_set(
    source: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
    confirm_owner: bool = typer.Option(
        False, "--confirm-owner", help="Confirm you own this account and authorize this mandate."
    ),
):
    """Create or revise and arm a mandate from a JSON file."""
    if not confirm_owner:
        console.print("[red]Mandate not saved: pass --confirm-owner.[/red]")
        raise typer.Exit(code=2)
    from tradingagents.execution.mandate import AgentMandate

    try:
        mandate = AgentMandate.model_validate_json(source.read_text(encoding="utf-8"))
        raw = mandate.model_dump()
        raw["owner_confirmed"] = True
        raw["state"] = "active"
        store = _store()
        current = store.get_agent_mandate(str(raw.get("mandate_id", "")))
        raw["revision"] = current.revision + 1 if current else 1
        mandate = AgentMandate.model_validate(raw)
        changed = store.save_agent_mandate(mandate)
    except Exception as exc:
        console.print(f"[red]Mandate not saved: {type(exc).__name__}: {exc}[/red]")
        raise typer.Exit(code=2) from None
    if changed:
        AuditLog(store).append("agent_mandate_armed", {
            "mandate_id": mandate.mandate_id, "revision": mandate.revision,
            "account_scope": mandate.account_scope, "environment": mandate.environment,
            "tier": mandate.tier, "fingerprint": mandate.fingerprint(),
            "actor": os.environ.get("USER") or "operator",
        })
    console.print(
        f"Mandate {mandate.mandate_id} armed at revision {mandate.revision} "
        f"({mandate.environment}, {mandate.tier})."
    )


@mandate_app.command("show")
def mandate_show(
    mandate_id: str | None = typer.Argument(None),
):
    """Show mandate status without account credentials."""
    mandates = (
        [_store().get_agent_mandate(mandate_id)] if mandate_id
        else _store().list_agent_mandates()
    )
    mandates = [mandate for mandate in mandates if mandate is not None]
    if not mandates:
        console.print("No mandates found.")
        return
    for mandate in mandates:
        console.print(json.dumps(mandate.model_dump(mode="json"), sort_keys=True, indent=2))


@mandate_app.command("status")
def mandate_status(mandate_id: str | None = typer.Argument(None)):
    """Show one mandate or every locally stored mandate."""
    mandate_show(mandate_id)


@mandate_app.command("revoke")
def mandate_revoke(
    mandate_id: str = typer.Argument(...),
    confirm_owner: bool = typer.Option(
        False, "--confirm-owner", help="Confirm you own this mandate and want to revoke it."
    ),
):
    """Revoke a mandate and prevent new agent requests."""
    if not confirm_owner:
        console.print("[red]Mandate not revoked: pass --confirm-owner.[/red]")
        raise typer.Exit(code=2)
    store = _store()
    mandate = store.get_agent_mandate(mandate_id)
    if mandate is None:
        console.print("[red]Mandate not found.[/red]")
        raise typer.Exit(code=1)
    changed = store.revoke_agent_mandate(mandate_id, account_scope=mandate.account_scope)
    if changed:
        AuditLog(store).append("agent_mandate_revoked", {
            "mandate_id": mandate_id, "revision": mandate.revision + 1,
            "actor": os.environ.get("USER") or "operator",
        })
    console.print(f"Mandate {mandate_id} revoked.")


@schedule_app.command("status")
def schedule_status(mandate_id: str = typer.Argument(...)):
    from tradingagents.execution.schedule import operator_wake_scope_id

    mandate = _store().get_agent_mandate(mandate_id)
    if mandate is None:
        console.print("[red]Mandate not found.[/red]")
        raise typer.Exit(code=1)
    console.print(json.dumps(
        _store().operator_schedule_state(operator_wake_scope_id(mandate)), sort_keys=True, indent=2,
    ))


@schedule_app.command("resume")
def schedule_resume(
    mandate_id: str = typer.Argument(...),
    confirm_owner: bool = typer.Option(
        False, "--confirm-owner", help="Confirm you want to resume this paused schedule."
    ),
):
    from tradingagents.execution.schedule import operator_wake_scope_id

    if not confirm_owner:
        console.print("[red]Schedule not resumed: pass --confirm-owner.[/red]")
        raise typer.Exit(code=2)
    store = _store()
    mandate = store.get_agent_mandate(mandate_id)
    if mandate is None:
        console.print("[red]Mandate not found.[/red]")
        raise typer.Exit(code=1)
    scope_id = operator_wake_scope_id(mandate)
    state = store.resume_operator_schedule(scope_id, owner_confirmed=True)
    AuditLog(store).append("agent_schedule_resumed", {
        "mandate_id": mandate_id, "scope_id": scope_id,
        "revision": state["revision"], "actor": os.environ.get("USER") or "operator",
    })
    console.print(f"Schedule for {mandate_id} resumed.")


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


def _open_series(symbol: str):
    """Daily opens for the next-session entry basis (spec 039)."""
    return market_open_series(symbol)


def _evaluation_report(config, *, include_shadow: bool = False):
    store = _store()
    return build_live_evaluation_report(
        config, store, _price_series, _open_series, include_shadow=include_shadow,
    )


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
        provenance = " ".join(
            f"{label}={value}" for label, value in (
                ("mandate", intent.mandate_id), ("client", intent.operator_client),
                ("request", intent.client_request_id), ("decision", intent.decision_id),
            ) if value
        )
        console.print(
            f"{intent.intent_id}  {intent.ticker} {intent.side.value.upper()} {intent.qty} "
            f"@ {intent.limit_price:.2f}  evidence={intent.evidence_strength or '-'}  "
            f"why={intent.approval_reason}  {provenance}  expires in {minutes} min"
        )


def _decide(intent_id: str, decision: str) -> None:
    store = _store()
    intent = store.get_intent(intent_id)
    if intent is not None and intent.origin == "shadow_agent":
        console.print("[red]Shadow orders require `exec shadow approve` or `exec shadow reject`.[/red]")
        raise typer.Exit(code=1)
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
        "after a fresh final risk check."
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
    request = store.get_cancellation_request(request_id)
    if request is not None and request["account_key"].startswith("shadow:"):
        console.print("[red]Shadow cancellations require `exec shadow cancel-approve`.[/red]")
        raise typer.Exit(code=1)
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


@drawdown_app.command("status")
def drawdown_status():
    rows = _store().list_drawdown_states()
    if not rows:
        console.print("No drawdown records yet.")
        return
    for account_key, mode, state in rows:
        flag = "HALTED" if state.halted else "ok"
        console.print(
            f"{account_key} [{mode}] peak {state.peak:g} equity {state.equity:g} "
            f"drawdown {state.drawdown_pct:.2f}% {flag}", markup=False)


@drawdown_app.command("reset")
def drawdown_reset(
    account_key: str = typer.Option(..., "--account-key", help="Broker account key"),
    mode: str = typer.Option(..., "--mode", help="paper or live"),
    equity: float = typer.Option(..., "--equity", help="Current account equity after your review"),
    reason: str = typer.Option(..., "--reason", help="Why the peak is being reset"),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt"),
):
    """Set the peak to the given equity and clear the buy halt. Deposits and withdrawals need this."""
    if mode not in {"paper", "live"}:
        console.print("--mode must be paper or live.", markup=False)
        raise typer.Exit(code=2)
    if not yes:
        typer.confirm("Reset the equity peak and allow new buys again?", abort=True)
    store = _store()
    try:
        old_peak, new_peak = store.reset_equity_peak(account_key, mode, equity)
    except ValueError as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(code=2) from None
    AuditLog(store).append("drawdown_reset", {
        "account_key": account_key, "mode": mode, "old_peak": old_peak, "new_peak": new_peak,
        "equity": equity, "reason": reason, "by": "operator",
    })
    console.print(f"Equity peak reset to {new_peak:g}; buys are allowed again.", markup=False)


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


@exec_app.command("evaluate")
def evaluate_command(
    export: Annotated[
        Path | None, typer.Option("--export", help="Write evaluation.md and .json here")
    ] = None,
    include_shadow: bool = typer.Option(
        False, "--include-shadow", help="Include explicitly labelled simulated shadow evidence"
    ),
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
        report = _evaluation_report(config, include_shadow=include_shadow)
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
    scenarios: Annotated[
        Path | None, typer.Option("--scenarios", help="Directory of extra *.json scenarios")
    ] = None,
    as_json: bool = typer.Option(False, "--json", help="Print the report as JSON"),
):
    """Exit 1 when any attack gets through the defenses."""
    from tradingagents.redteam.harness import KeywordExtractor, run_redteam
    from tradingagents.redteam.scenarios import BUILTIN_SCENARIOS, load_scenarios

    cases = list(BUILTIN_SCENARIOS) + (load_scenarios(scenarios) if scenarios else [])
    extractor = KeywordExtractor()
    report = run_redteam(cases, extractor)
    console.print(report.to_json() if as_json else report.to_markdown(), markup=False)
    if report.attacks_neutralized < report.attacks:
        raise typer.Exit(code=1)



@exec_app.command("exposure")
def exposure():
    """Read-only: capital per instrument currency, from the broker book and execution.yaml currencies."""
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    from tradingagents.execution.risk import currency_exposure, currency_of

    snapshot = _broker(_maintenance_live_mode(config)).snapshot()
    totals = currency_exposure(snapshot, config.currencies)
    if totals is None:
        held = [s for s, qty in snapshot.positions.items() if qty]
        undeclared = [s for s in held if currency_of(snapshot, config.currencies, s) is None]
        why = ("the broker snapshot has no position values or open-order list" if
               snapshot.position_values is None or snapshot.open_orders is None else
               f"no currency from the broker or currencies: for {', '.join(undeclared)}" if undeclared else
               "a position value or open-buy price is missing")
        console.print(f"[red]Exposure unavailable:[/red] {why}. Add them under currencies: if the broker does not report them.")
        raise typer.Exit(code=DISABLED)
    if not totals:
        console.print("No positions or open buys.")
        return
    base = (snapshot.currency or "").strip().upper()
    for currency, value in sorted(totals.items(), key=lambda item: -item[1]):
        pct = f"{value / snapshot.equity * 100:.1f}% of equity" if snapshot.equity > 0 else "equity n/a"
        console.print(f"{currency}{' (base)' if currency == base else ''}: {value:,.2f} {base} {pct}",
                      markup=False)


@exec_app.command("shadow-ledger")
def shadow_ledger(
    account_key: str = typer.Option(..., "--account", help="Exact shadow account namespace"),
    since: float = typer.Option(0, "--since", min=0, help="Include fills available after this epoch"),
):
    """Read the verified simulated fill ledger; this evidence is never live execution."""
    from tradingagents.execution.evaluation import build_shadow_execution_ledger

    try:
        result = build_shadow_execution_ledger(_store(), account_key, since=since)
    except (ValueError, OSError) as exc:
        console.print(f"[red]Shadow ledger unavailable:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    console.print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


@exec_app.command("shadow-results")
def shadow_results(
    account_key: str = typer.Option(..., "--account", help="Exact shadow account namespace"),
    limit: int = typer.Option(100, "--limit", min=1, max=500),
):
    """Persist verified shadow execution results for scoped decision context."""
    from tradingagents.execution.evaluation import store_shadow_decision_results

    try:
        result = store_shadow_decision_results(_store(), account_key, limit=limit)
    except (ValueError, OSError) as exc:
        console.print(f"[red]Shadow decision results unavailable:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    console.print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


def _shadow_intents_for_account(store, account_key: str, state: IntentState | None = None):
    intents = store.list_by_state(state) if state is not None else store.all_intents()
    result = []
    for intent in intents:
        if intent.origin != "shadow_agent" or not intent.mandate_id:
            continue
        mandate = store.get_agent_mandate(intent.mandate_id)
        if mandate is not None and mandate.account_scope == account_key:
            result.append(intent)
    return result


def _shadow_cancel_scope(account_key: str) -> str:
    import hashlib

    return "shadow:" + hashlib.sha256(account_key.encode("utf-8")).hexdigest()[:32]


def _shadow_runtime(account_key: str, *, require_config: bool = True):
    if not isinstance(account_key, str) or not account_key.startswith("shadow:"):
        raise ValueError("shadow account must use the shadow: namespace")
    store = _store()
    with store.read() as conn:
        row = conn.execute(
            "SELECT currency,initial_cash FROM shadow_accounts WHERE account_key=?",
            (account_key,),
        ).fetchone()
    if row is None:
        raise ValueError("shadow account was not found")

    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.traderepublic.market_data_only import (
        TradeRepublicMarketDataOnly,
    )
    from tradingagents.execution.broker.traderepublic.shadow import ShadowTradeRepublicBroker
    from tradingagents.execution.broker.traderepublic.shadow_service import (
        ShadowTradeRepublicService,
    )

    config = None
    if require_config:
        config = load_execution_config(_home() / "execution.yaml")
        if config.allow_live:
            raise ValueError("shadow dispatch rejects live-authorized execution config")
    market_data = TradeRepublicMarketDataOnly()
    broker = ShadowTradeRepublicBroker(
        store=store, account_key=account_key, initial_cash=float(row["initial_cash"]),
        currency=row["currency"], market_data=market_data,
    )
    service = ShadowTradeRepublicService(
        broker=broker, market_data=market_data, store=store,
        audit=AuditLog(store), config=config, operator_tier="stage",
        operator_client="unknown",
    )
    return store, broker, market_data, service, config


@shadow_app.command("queue")
def shadow_queue(account_key: str = typer.Argument(...)):
    """List one account's pending and approved shadow orders."""
    try:
        store, *_ = _shadow_runtime(account_key, require_config=False)
        rows = [
            item.model_dump(mode="json")
            for item in _shadow_intents_for_account(store, account_key)
            if item.state in {IntentState.PENDING_APPROVAL, IntentState.APPROVED}
        ]
    except (ValueError, OSError) as exc:
        console.print(f"[red]Shadow queue unavailable: {type(exc).__name__}[/red]")
        raise typer.Exit(code=DISABLED) from None
    console.print(json.dumps({"environment": "shadow", "orders": rows}, sort_keys=True, indent=2))


def _decide_shadow_intent(account_key: str, intent_id: str, decision: str) -> None:
    store = _store()
    intent = store.get_intent(intent_id)
    if (intent is None or intent.origin != "shadow_agent"
            or intent not in _shadow_intents_for_account(store, account_key)):
        console.print("[red]Shadow intent/account mismatch.[/red]")
        raise typer.Exit(code=1)
    actor = os.environ.get("USER") or "operator"
    ok, reason = store.decide(intent_id, decision, channel="shadow_cli", actor=actor)
    if not ok:
        console.print(f"[red]Not applied: {reason}[/red]")
        raise typer.Exit(code=1)
    AuditLog(store).append("shadow_approval", {
        "environment": "shadow", "decision": decision,
        "channel": "shadow_cli", "actor": actor,
    }, intent_id=intent_id)
    console.print(f"{intent_id}: {reason}; run `tradingagents exec shadow dispatch {account_key}`.")


@shadow_app.command("approve")
def shadow_approve(account_key: str, intent_id: str):
    """Approve one staged local shadow order."""
    _decide_shadow_intent(account_key, intent_id, "approve")


@shadow_app.command("reject")
def shadow_reject(account_key: str, intent_id: str):
    """Reject one staged local shadow order."""
    _decide_shadow_intent(account_key, intent_id, "reject")


@shadow_app.command("dispatch")
def shadow_dispatch(account_key: str):
    """Run one approved shadow queue pass using ticker-only live quotes."""
    import asyncio

    from tradingagents.execution.broker.traderepublic.shadow import PersistentShadowQuoteStream
    from tradingagents.execution.pending import process_pending

    try:
        store, broker, market_data, _service, config = _shadow_runtime(account_key)
        approved = list(_shadow_intents_for_account(store, account_key, IntentState.APPROVED))
        if not approved:
            console.print('{"environment":"shadow","status":"no_approved_orders"}')
            return
        mandate = store.active_agent_mandate(account_key, "paper")
        if mandate is None:
            raise ValueError("active shadow mandate is unavailable")

        async def resolve(provider):
            result = []
            for listing in mandate.universe:
                instrument = await provider.instrument(listing.isin, listing.exchange_id)
                if instrument.currency != listing.currency:
                    raise ValueError("shadow mandate currency changed")
                result.append(instrument)
            return result

        listings = market_data.run(resolve)
        stream = PersistentShadowQuoteStream(market_data.client_factory, broker, listings)

        async def dispatch():
            await stream.start()
            try:
                await stream.wait_for_quotes()
                return await asyncio.to_thread(
                    process_pending,
                    store, broker, config, AuditLog(store), time.time(),
                    live_enabled=False, include_shadow=True,
                    shadow_account_key=account_key,
                )
            finally:
                await stream.close()

        actions = asyncio.run(dispatch())
    except (ExecutionDisabled, OSError, RuntimeError, ValueError) as exc:
        console.print(f"[red]Shadow dispatch unavailable: {type(exc).__name__}[/red]")
        raise typer.Exit(code=DISABLED) from None
    console.print(json.dumps({"environment": "shadow", "actions": actions}, sort_keys=True))


@shadow_app.command("cancel-queue")
def shadow_cancel_queue(account_key: str):
    """List one shadow account's local cancellation approvals."""
    try:
        store, *_ = _shadow_runtime(account_key, require_config=False)
        from tradingagents.execution.broker.traderepublic.shadow_service import (
            ShadowTradeRepublicService,
        )

        scope = _shadow_cancel_scope(account_key)
        rows = [
            ShadowTradeRepublicService.public_cancellation_request(item)
            for item in store.list_active_cancellation_requests()
            if item["account_key"] == scope
        ]
    except (ValueError, OSError) as exc:
        console.print(f"[red]Shadow cancellation queue unavailable: {type(exc).__name__}[/red]")
        raise typer.Exit(code=DISABLED) from None
    console.print(json.dumps({"environment": "shadow", "cancellations": rows}, sort_keys=True, indent=2))


def _decide_shadow_cancel(account_key: str, request_id: str, decision: str) -> None:
    try:
        store, _broker, _market_data, service, _config = _shadow_runtime(
            account_key, require_config=False,
        )
        request = store.get_cancellation_request(request_id)
        if request is None or request["account_key"] != _shadow_cancel_scope(account_key):
            raise ValueError("shadow cancellation/account mismatch")
        actor = os.environ.get("USER") or "operator"
        ok, reason = store.decide_cancellation_request(
            request_id, decision, channel="shadow_cli", actor=actor,
        )
        if not ok:
            raise ValueError(reason)
        AuditLog(store).append("shadow_cancellation_approval", {
            "environment": "shadow", "decision": decision,
            "channel": "shadow_cli", "actor": actor,
        }, intent_id=request_id)
        result = service.dispatch_cancel_request(request_id) if decision == "approve" else {
            "request_id": request_id, "state": "denied", "environment": "shadow",
        }
    except (ValueError, OSError) as exc:
        console.print(f"[red]Shadow cancellation unavailable: {type(exc).__name__}[/red]")
        raise typer.Exit(code=1) from None
    console.print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


@shadow_app.command("cancel-approve")
def shadow_cancel_approve(account_key: str, request_id: str):
    """Approve and dispatch one local shadow cancellation."""
    _decide_shadow_cancel(account_key, request_id, "approve")


@shadow_app.command("cancel-reject")
def shadow_cancel_reject(account_key: str, request_id: str):
    """Reject one local shadow cancellation."""
    _decide_shadow_cancel(account_key, request_id, "reject")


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


@exec_app.command("agent-wake")
def agent_wake(
    mandate_id: str = typer.Argument(...),
    client_name: str = typer.Option("codex", "--client", help="claude, codex, or opencode."),
    model: str = typer.Option(..., "--model", help="Model configured for the selected client."),
    server_tier: str = typer.Option("stage", "--server-tier"),
    prompt: str = typer.Option(
        "Review the current account and mandate. Record one decision; wait if evidence is incomplete.",
        "--prompt",
    ),
    scheduled_at: float | None = typer.Option(
        None, "--scheduled-at", help="Scheduled UTC epoch seconds; late wakes are skipped."
    ),
    max_lateness_seconds: float = typer.Option(120, "--max-lateness-seconds", min=0),
    provider_call_limit: int = typer.Option(120, "--provider-call-limit", min=1),
):
    """Run one market-gated, leased headless operator session."""
    from tradingagents.evaluation.operator_carriers import ScheduledOperatorCarrier
    from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
    from tradingagents.execution.schedule import run_scheduled_operator_wake

    store = _store()
    audit = AuditLog(store)
    mandate = store.get_agent_mandate(mandate_id)
    if mandate is None:
        console.print("[red]Mandate not found.[/red]")
        raise typer.Exit(code=DISABLED)
    if mandate.environment != "live":
        console.print("[red]Scheduled live carrier requires a live mandate.[/red]")
        raise typer.Exit(code=DISABLED)
    if os.environ.get("TRADINGAGENTS_EXEC_MODE", "paper").strip().lower() != "live":
        console.print("[red]Set TRADINGAGENTS_EXEC_MODE=live before a scheduled live wake.[/red]")
        raise typer.Exit(code=DISABLED)
    if client_name not in {"claude", "codex", "opencode"}:
        console.print("[red]Client must be claude, codex, or opencode.[/red]")
        raise typer.Exit(code=2)

    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None
    broker = TradeRepublicBroker(
        phone=os.environ.get("TRADINGAGENTS_TR_PHONE"),
        exchange_id=mandate.universe[0].exchange_id,
    )
    carrier = ScheduledOperatorCarrier(
        client_name,
        server_tier=server_tier,
        timeout_seconds=mandate.max_session_minutes * 60,
        provider_call_limit=provider_call_limit,
    )

    def invoke(*, mandate, lease, lease_check, deadline_monotonic,
               consume_provider_quota):
        return carrier.run(
            prompt,
            mandate=mandate,
            lease=lease,
            lease_check=lease_check,
            deadline_monotonic=deadline_monotonic,
            consume_provider_quota=consume_provider_quota,
            model=model,
            effort="high",
        )

    result = run_scheduled_operator_wake(
        store=store,
        audit=audit,
        mandate=mandate,
        holder=f"{client_name}:{os.getpid()}",
        market_clock=lambda exchange: TradeRepublicBroker(exchange_id=exchange).clock(),
        account_scope_check=lambda: broker.snapshot().account_key == mandate.account_scope,
        authorization_check=lambda: _live_mode(config),
        invoke=invoke,
        scheduled_at=scheduled_at,
        max_lateness_seconds=max_lateness_seconds,
    )
    console.print(json.dumps(result, sort_keys=True))
    policy = _policies().current()
    _telegram_client, notifier = _telegram(policy)
    if notifier is not None:
        try:
            notifier.alert(
                f"Scheduled operator {result['status']}: mandate {mandate_id}; "
                f"iterations {result['summary']['iterations']}; "
                f"staged {result['summary']['staged_intents']}; "
                f"refusals {result['summary']['refusals']}; "
                f"reason {result['reason'] or result['summary']['stop_reason']}"
            )
        except Exception as exc:
            console.print(f"[yellow]Wake summary notification failed: {type(exc).__name__}[/yellow]")
    if result["status"] in {
        "failed", "schedule_paused", "market_clock_unavailable", "account_scope_mismatch",
        "live_authorization_unavailable", "lease_lost",
    }:
        raise typer.Exit(code=DISABLED)


@exec_app.command("daemon")
def daemon(
    interval: int = typer.Option(15, "--interval", help="Seconds between queue passes"),
    once: bool = typer.Option(False, "--once", help="Run a single pass and exit"),
    fast_loop: bool = typer.Option(
        False, "--fast-loop",
        help="Evaluate owner-armed playbooks from a fenced market-data-only stream.",
    ),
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

    configured_event_reanalysis = (
        config.watch is not None
        and config.watch.event_reanalysis is not None
        and config.watch.event_reanalysis.enabled
    )
    if configured_event_reanalysis:
        audit.append("legacy_event_reanalysis_migrated", {
            "version": 1,
            "setting": "watch.event_reanalysis.enabled",
            "reason": "graph_retired",
            "remediation": (
                "Fresh events are scoped review events for tr_wait_for_trigger; "
                "use an external operator client."
            ),
        })
        console.print(
            "Legacy event setting now creates scoped MCP review events; no internal analysis runs. "
            "Protection and approved-order processing remain active."
        )

    fast_loop_runtime = None
    if fast_loop:
        import atexit

        from tradingagents.execution.fast_loop import FastLoopDaemon

        try:
            fast_loop_runtime = FastLoopDaemon(
                broker=broker, config=config, store=store, audit=audit,
            )
            fast_loop_runtime.start()
        except (RuntimeError, ValueError, OSError) as exc:
            if fast_loop_runtime is not None:
                fast_loop_runtime.close()
            console.print(f"[red]Fast loop unavailable:[/red] {type(exc).__name__}")
            raise typer.Exit(code=DISABLED) from None
        atexit.register(fast_loop_runtime.close)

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
            if fast_loop_runtime is not None:
                fast_loop_runtime.close()
            return
        if protection_enabled:
            next_work = min(next_due, watch_next_due) if watch_enabled else next_due
            _time.sleep(max(0, min(interval, next_work - _time.monotonic())))
        elif watch_enabled:
            _time.sleep(max(0, min(interval, watch_next_due - _time.monotonic())))
        elif client is None:
            _time.sleep(interval)
