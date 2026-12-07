"""The broker contract the execution layer depends on.

Adapters only talk to the venue; they apply no policy or limits.
"""

from __future__ import annotations

import math
import re
from typing import Protocol

from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    MarketClock,
    OrderIntent,
    ProtectionCapabilities,
    StockMarketSnapshot,
    StopSpec,
)


class BrokerError(RuntimeError):
    """The venue rejected or failed the request; the order was not placed."""


class BrokerNotSent(BrokerError):
    """The local dispatch boundary proves no worker/request was started.

    This narrow proof permits preparing a retry. A generic BrokerError or a
    later order lookup returning 404 does not establish this guarantee.
    """


class BrokerUnknownResult(BrokerError):
    """The request may or may not have reached the venue; reconcile by client_order_id."""


class ModeMismatch(BrokerError):
    """The configured mode (paper/live) does not match the account behind the credentials."""


def validate_ioc_exit(intent: OrderIntent, mode: str) -> None:
    """Validate the dedicated whole-equity SELL protocol before dispatch."""
    if (intent.mode != mode or intent.exit_protection_mode != "serial_ioc"
            or intent.side.value != "sell" or type(intent.qty) is not int or intent.qty <= 0
            or not math.isfinite(intent.limit_price) or intent.limit_price <= 0
            or not intent.client_order_id.strip()
            or not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", intent.ticker.strip().upper())):
        raise BrokerError("invalid serial IOC equity exit request")


class BrokerPort(Protocol):
    def snapshot(self) -> BrokerSnapshot: ...

    def clock(self) -> MarketClock: ...

    def find_order(self, client_order_id: str) -> BrokerOrder | None: ...

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder: ...

    def submit_market(self, intent: OrderIntent) -> BrokerOrder: ...

    def submit_ioc_exit(self, intent: OrderIntent) -> BrokerOrder: ...

    def capabilities(self) -> ProtectionCapabilities: ...

    def submit_stop(self, stop: StopSpec) -> BrokerOrder: ...

    def submit_protected_entry(self, intent: OrderIntent, stop: StopSpec) -> BrokerOrder: ...

    def submit_protected_exit(self, intent: OrderIntent, stop: StopSpec,
                              existing_stop_id: str) -> BrokerOrder: ...

    def cancel(self, order_id: str) -> None: ...


class StockMarketDataPort(Protocol):
    """Read-only, explicitly bounded stock snapshots for the execution watch."""

    def market_snapshot(self, symbols: list[str], timeout_seconds: float) -> StockMarketSnapshot: ...
