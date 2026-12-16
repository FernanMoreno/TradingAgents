"""Deterministic external-decision fixtures for execution tests."""

from collections.abc import Callable

from tradingagents.execution.intents import build_intent
from tradingagents.execution.runner import RunOutcome, submit_prepared_intent


def submit_rating(
    rating: str,
    ticker: str,
    trade_date: str,
    config,
    broker,
    store,
    audit,
    run_id: str,
    reference_price: Callable[[str], float] = lambda _ticker: 100.0,
    *,
    tag: str = "external_client",
    **kwargs,
) -> RunOutcome:
    """Prepare one external rating and exercise the real deterministic gate."""
    snapshot = broker.snapshot()
    audit.append("equity", {
        "version": 1,
        "ticker": ticker,
        "trade_date": trade_date,
        "run_id": run_id,
        "equity": snapshot.equity,
        "account_mode": "paper",
        "snapshot": snapshot.model_dump(mode="json"),
        "limits": config.limits.model_dump(mode="json"),
    })
    intent = build_intent(
        {"rating": rating}, None, ticker, trade_date, run_id, config,
        snapshot, reference_price(ticker),
    )
    if intent is None:
        audit.append("decision", {
            "ticker": ticker,
            "trade_date": trade_date,
            "run_id": run_id,
            "account_mode": "paper",
            "config_tag": tag,
            "rating": rating,
            "result": "no_action",
        })
        return RunOutcome(None, None, "no_action")
    audit.append("decision", {
        "ticker": ticker,
        "trade_date": trade_date,
        "run_id": run_id,
        "account_mode": "paper",
        "config_tag": tag,
        "rating": rating,
        "qty": intent.qty,
        "sizing_source": intent.sizing_source,
    }, intent_id=intent.intent_id)
    return submit_prepared_intent(intent, config, broker, store, audit, **kwargs)
