"""`tradingagents exec`: run analyses into the paper broker, kill switch, audit.

Exit codes: 0 ok, 2 bad arguments, 3 execution disabled (config, mode, kill switch).
"""

from __future__ import annotations

import os
from pathlib import Path

import typer
from rich.console import Console

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionDisabled, load_execution_config
from tradingagents.execution.store import ExecutionStore

console = Console()
exec_app = typer.Typer(help="Order execution behind the deterministic risk gate (paper only for now).")
kill_app = typer.Typer(help="Kill switch: block every new order until an operator turns it off.")
audit_app = typer.Typer(help="Inspect and verify the hash-chained audit ledger.")
exec_app.add_typer(kill_app, name="kill")
exec_app.add_typer(audit_app, name="audit")

DISABLED = 3


def _home() -> Path:
    default = Path.home() / ".tradingagents" / "execution"
    return Path(os.environ.get("TRADINGAGENTS_EXEC_HOME") or default)


def _store() -> ExecutionStore:
    return ExecutionStore(_home() / "state.db")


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
    tickers: str = typer.Option(..., "--tickers", help="Comma-separated tickers from the universe"),
    date: str = typer.Option(None, "--date", help="Analysis date YYYY-MM-DD (default today)"),
    analysts: str = typer.Option(None, "--analysts", help="Comma-separated analysts; omit for all four"),
):
    """Analyze each ticker against the broker book and send gated paper orders."""
    mode = (os.environ.get("TRADINGAGENTS_EXEC_MODE") or "paper").strip().lower()
    if mode != "paper":
        console.print("[red]Only paper execution is enabled in this version.[/red]")
        raise typer.Exit(code=DISABLED)
    try:
        config = load_execution_config(_home() / "execution.yaml")
    except ExecutionDisabled as exc:
        console.print(f"[red]Execution disabled:[/red] {exc}")
        raise typer.Exit(code=DISABLED) from None

    store = _store()
    if store.kill_switch().active:
        console.print("[red]Kill switch is active; nothing will be sent.[/red]")
        raise typer.Exit(code=DISABLED)

    from tradingagents.dataflows.utils import get_current_date
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.execution.broker.alpaca import AlpacaBroker
    from tradingagents.execution.runner import run_ticker
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    broker = AlpacaBroker(paper=True, api_key=os.environ.get("ALPACA_API_KEY"),
                          secret_key=os.environ.get("ALPACA_SECRET_KEY"))
    kwargs = {"config": DEFAULT_CONFIG.copy()}
    if analysts:
        kwargs["selected_analysts"] = [a.strip().lower() for a in analysts.split(",") if a.strip()]
    graph = TradingAgentsGraph(**kwargs)
    audit = AuditLog(store)
    trade_date = date or get_current_date()
    # Deterministic per date: rerunning the same day yields the same
    # client_order_id, so an already-sent order is never sent twice.
    run_id = f"exec-{trade_date}"
    evidence_fn = _evidence_fn(graph, config) if config.evidence.enabled else None

    for ticker in [t.strip().upper() for t in tickers.split(",") if t.strip()]:
        outcome = run_ticker(graph, ticker, trade_date, config, broker, store, audit,
                             run_id=run_id, reference_price=_reference_price,
                             evidence_fn=evidence_fn)
        qty = outcome.intent.qty if outcome.intent else "-"
        state = outcome.state.value if outcome.state else "none"
        console.print(f"{ticker}: {state} qty={qty} reason={outcome.reason or '-'}")
