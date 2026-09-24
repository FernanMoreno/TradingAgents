"""The broker contract the execution layer depends on.

Adapters only talk to the venue; they apply no policy or limits.
"""

from __future__ import annotations

from typing import Protocol

from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, MarketClock, OrderIntent


class BrokerError(RuntimeError):
    """The venue rejected or failed the request; the order was not placed."""


class BrokerUnknownResult(BrokerError):
    """The request may or may not have reached the venue; reconcile by client_order_id."""


class ModeMismatch(BrokerError):
    """The configured mode (paper/live) does not match the account behind the credentials."""


class BrokerPort(Protocol):
    def snapshot(self) -> BrokerSnapshot: ...

    def clock(self) -> MarketClock: ...

    def find_order(self, client_order_id: str) -> BrokerOrder | None: ...

    def submit_limit(self, intent: OrderIntent) -> BrokerOrder: ...

    def cancel(self, order_id: str) -> None: ...
