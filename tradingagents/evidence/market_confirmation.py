"""Did the market react? Latest bar vs the preceding 20 bars."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

_LOOKBACK = 20


@dataclass
class MarketMove:
    return_pct: float
    volume_ratio: float


def market_move(ohlcv: pd.DataFrame | None) -> MarketMove | None:
    """Return of the last close vs the previous one and volume vs its 20-bar average."""
    if ohlcv is None or len(ohlcv) < _LOOKBACK + 1 or not {"Close", "Volume"} <= set(ohlcv.columns):
        return None
    closes = ohlcv["Close"].astype(float)
    volumes = ohlcv["Volume"].astype(float)
    previous, last = closes.iloc[-2], closes.iloc[-1]
    baseline = volumes.iloc[-(_LOOKBACK + 1):-1].mean()
    if previous <= 0 or baseline <= 0:
        return None
    return MarketMove(return_pct=(last / previous - 1) * 100, volume_ratio=volumes.iloc[-1] / baseline)
