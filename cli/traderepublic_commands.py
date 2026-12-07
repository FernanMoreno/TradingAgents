"""Trade Republic CLI for read workflows and guarded order staging."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Annotated

import typer
from rich.console import Console

from tradingagents.execution.broker.traderepublic.client import (
    TradeRepublicSession,
    TRSettings,
    default_session_store,
)
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

console = Console()
tr_app = typer.Typer(help="Trade Republic account, favorites, charts, analysis, and order requests.")
order_app = typer.Typer(help="Preview, request, or cancel Trade Republic orders.")
tr_app.add_typer(order_app, name="order")


def service_factory() -> TradeRepublicService:
    return TradeRepublicService()


def _show(value) -> None:
    console.print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2), markup=False)


def _fail(operation: str, exc: Exception) -> None:
    # Broker bodies and authentication headers are never included in CLI errors.
    console.print(f"Trade Republic {operation} failed ({type(exc).__name__}).", markup=False)
    raise typer.Exit(code=1) from None


@tr_app.command("login")
def login() -> None:
    """Sign in using hidden terminal prompts; PIN and authenticator code are not saved."""
    phone = os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip()
    if not phone:
        console.print("Set TRADINGAGENTS_TR_PHONE in the environment first.")
        raise typer.Exit(code=2)
    pin = typer.prompt("Trade Republic PIN", hide_input=True)
    session = TradeRepublicSession(phone, store=default_session_store(), settings=TRSettings())

    async def finish():
        try:
            challenge = await session.start_login(pin)
            code = None
            if challenge.required_action == "AUTHENTICATOR_VERIFICATION":
                code = typer.prompt("Authenticator code", hide_input=True)
            elif challenge.required_action:
                console.print("Confirm the sign-in in the Trade Republic app.")
            await session.complete_login(challenge, code)
        finally:
            await session.aclose()

    try:
        asyncio.run(finish())
    except Exception as exc:
        _fail("login", exc)
    console.print("Trade Republic session saved in the selected secure session store.")


@tr_app.command("logout")
def logout() -> None:
    """Forget the saved session for the configured phone number."""
    phone = os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip()
    if not phone:
        console.print("Set TRADINGAGENTS_TR_PHONE in the environment first.")
        raise typer.Exit(code=2)
    session = TradeRepublicSession(phone, store=default_session_store())
    try:
        asyncio.run(session.logout())
    except Exception as exc:
        _fail("logout", exc)
    console.print("Trade Republic session removed.")


@tr_app.command("account")
def account() -> None:
    try:
        _show(service_factory().account_snapshot())
    except Exception as exc:
        _fail("account read", exc)


@tr_app.command("watchlists")
def watchlists() -> None:
    try:
        _show(service_factory().watchlists())
    except Exception as exc:
        _fail("watchlist read", exc)


@tr_app.command("search")
def search(
    query: Annotated[str, typer.Argument(help="Instrument name, ticker, or ISIN")],
    asset_type: Annotated[str, typer.Option("--type", help="stock, fund, derivative, crypto, or bond")] = "stock",
    page: Annotated[int, typer.Option(min=1)] = 1,
) -> None:
    try:
        _show(service_factory().search(query, asset_type=asset_type, page=page))
    except Exception as exc:
        _fail("instrument search", exc)


@tr_app.command("instrument")
def instrument(
    isin: Annotated[str, typer.Argument(help="Instrument ISIN")],
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    try:
        _show(service_factory().instrument(isin, exchange_id))
    except Exception as exc:
        _fail("instrument read", exc)


@tr_app.command("quote")
def quote(
    isin: Annotated[str, typer.Argument(help="Instrument ISIN")],
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    try:
        _show(service_factory().quote(isin, exchange_id))
    except Exception as exc:
        _fail("quote read", exc)


@tr_app.command("candles")
def candles(
    isin: Annotated[str, typer.Argument(help="Instrument ISIN")],
    range_: Annotated[str, typer.Option("--range", help="1d, 5d, 1m, 3m, 1y, or max")] = "1y",
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    try:
        _show(service_factory().candles(isin, range_=range_, exchange_id=exchange_id))
    except Exception as exc:
        _fail("candle read", exc)


@tr_app.command("analyze")
def analyze(
    isin: Annotated[str, typer.Argument(help="Instrument ISIN")],
    indicators: Annotated[list[str], typer.Option("--indicator", help="Repeat for each indicator")],
    range_: Annotated[str, typer.Option("--range")] = "1y",
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    try:
        _show(service_factory().analyze(isin, indicators, range_=range_, exchange_id=exchange_id))
    except Exception as exc:
        _fail("chart analysis", exc)


@tr_app.command("orders")
def orders(
    include_terminated: Annotated[bool, typer.Option("--include-terminated")] = False,
) -> None:
    try:
        _show(service_factory().orders(include_terminated=include_terminated))
    except Exception as exc:
        _fail("order read", exc)


@order_app.command("preview")
def preview_order(
    isin: Annotated[str, typer.Option("--isin")],
    side: Annotated[str, typer.Option("--side", help="buy or sell")],
    quantity: Annotated[int, typer.Option("--quantity", min=1)],
    order_type: Annotated[str, typer.Option("--order-type", help="limit or market")] = "limit",
    limit_price: Annotated[float | None, typer.Option("--limit-price", min=0)] = None,
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    try:
        _show(service_factory().preview_order(
            isin=isin, exchange_id=exchange_id, side=side, quantity=quantity,
            order_type=order_type, limit_price=limit_price,
        ))
    except Exception as exc:
        _fail("order preview", exc)


@order_app.command("request")
def request_order(
    isin: Annotated[str, typer.Option("--isin")],
    side: Annotated[str, typer.Option("--side", help="buy or sell")],
    quantity: Annotated[int, typer.Option("--quantity", min=1)],
    order_type: Annotated[str, typer.Option("--order-type", help="limit or market")] = "limit",
    limit_price: Annotated[float | None, typer.Option("--limit-price", min=0)] = None,
    exchange_id: Annotated[str | None, typer.Option("--exchange", "--exchange-id")] = None,
) -> None:
    """Queue an exact order intent. A human must approve it before the daemon submits."""
    try:
        result = service_factory().request_order(
            isin=isin, exchange_id=exchange_id, side=side, quantity=quantity,
            order_type=order_type, limit_price=limit_price,
        )
        _show(result)
        if result.get("state") == "pending_approval":
            console.print("Approve with `tradingagents exec queue approve <intent_id>`; execution rechecks risk.")
    except Exception as exc:
        _fail("order request", exc)


@order_app.command("cancel")
def cancel_order(
    order_id: Annotated[str, typer.Argument(help="Trade Republic order id")],
    yes: Annotated[bool, typer.Option("--yes", help="Confirm cancellation")] = False,
) -> None:
    """Cancel an open order after a separate terminal confirmation."""
    if not yes and not typer.confirm(f"Cancel Trade Republic order {order_id}?"):
        raise typer.Exit(code=1)
    try:
        result = service_factory().cancel_order(order_id)
    except Exception as exc:
        _fail("order cancellation", exc)
    _show(result)
