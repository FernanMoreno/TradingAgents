"""Exact Trade Republic listing resolution for executable workflows."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict

from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity


class UnresolvedInstrumentError(ValueError):
    """Instrument lookup was absent, ambiguous, or incompatible with account currency."""


class ResolvedInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    isin: str
    exchange_id: str
    currency: str
    source: Literal["explicit_config", "traderepublic_watchlist", "traderepublic_search"]
    resolved_at: datetime


class InstrumentResolver:
    """Resolve a symbol to one validated ISIN/exchange/currency listing."""

    def __init__(
        self,
        *,
        explicit_map: dict[str, dict] | None = None,
        watchlist: Callable[[str], list[InstrumentIdentity]] | None = None,
        discover: Callable[[str], list[InstrumentIdentity]] | None = None,
        validate_explicit: Callable[[InstrumentIdentity], InstrumentIdentity] | None = None,
    ):
        self.explicit_map = {
            str(ticker).strip().upper(): value
            for ticker, value in (explicit_map or {}).items()
        }
        self.watchlist = watchlist
        self.discover = discover
        self.validate_explicit = validate_explicit
        self._cache: dict[tuple[str, str | None], ResolvedInstrument] = {}

    def resolve(self, ticker: str, *, account_currency: str | None = None) -> ResolvedInstrument:
        if not isinstance(ticker, str) or not ticker.strip():
            raise UnresolvedInstrumentError("unresolved_instrument: ticker is required")
        symbol = ticker.strip().upper()
        currency = account_currency.strip().upper() if account_currency else None
        key = (symbol, currency)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        configured = self.explicit_map.get(symbol)
        if configured is not None:
            try:
                identity = InstrumentIdentity(
                    isin=configured["isin"],
                    exchange_id=configured["exchange_id"],
                    ticker=configured.get("ticker", symbol),
                    currency=configured["currency"],
                    data_symbol=configured.get("data_symbol"),
                )
                if self.validate_explicit is not None:
                    identity = self.validate_explicit(identity)
            except Exception as exc:
                raise UnresolvedInstrumentError(
                    f"unresolved_instrument: invalid or conflicting configured listing ({type(exc).__name__})"
                ) from None
            result = self._resolved(identity, "explicit_config", currency)
            self._cache[key] = result
            return result

        identities: list[InstrumentIdentity] = []
        source: Literal["traderepublic_watchlist", "traderepublic_search"]
        if self.watchlist is not None:
            identities = self.watchlist(symbol)
            source = "traderepublic_watchlist"
        else:
            source = "traderepublic_search"
        if not identities and self.discover is not None:
            identities = self.discover(symbol)
            source = "traderepublic_search"
        if not identities:
            raise UnresolvedInstrumentError("unresolved_instrument: no Trade Republic listing found")

        candidates = [InstrumentIdentity.model_validate(item) for item in identities]
        matching = [item for item in candidates if item.currency == currency] if currency else candidates
        if currency and not matching:
            choices = ", ".join(sorted({item.currency or "unknown" for item in candidates}))
            raise UnresolvedInstrumentError(
                f"currency_mismatch: {symbol} listings use {choices}; account uses {currency}"
            )
        if len(matching) != 1:
            raise UnresolvedInstrumentError(
                f"ambiguous_instrument: {symbol} resolves to {len(matching)} eligible listings"
            )
        result = self._resolved(matching[0], source, currency)
        self._cache[key] = result
        return result

    @staticmethod
    def _resolved(
        identity: InstrumentIdentity,
        source: Literal["explicit_config", "traderepublic_watchlist", "traderepublic_search"],
        account_currency: str | None,
    ) -> ResolvedInstrument:
        if not identity.currency:
            raise UnresolvedInstrumentError("unresolved_instrument: listing currency is unavailable")
        if account_currency and identity.currency != account_currency:
            raise UnresolvedInstrumentError(
                f"currency_mismatch: listing uses {identity.currency}; account uses {account_currency}"
            )
        return ResolvedInstrument(
            ticker=identity.ticker,
            isin=identity.isin,
            exchange_id=identity.exchange_id,
            currency=identity.currency,
            source=source,
            resolved_at=datetime.now(timezone.utc),
        )
