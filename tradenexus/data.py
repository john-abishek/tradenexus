"""Market data. Bars are a dict of symbol -> DataFrame indexed by date with
columns open, high, low, close, volume (split- and dividend-adjusted)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

Bars = dict[str, pd.DataFrame]
COLUMNS = ["open", "high", "low", "close", "volume"]


def load_alpaca_bars(key: str, secret: str, symbols: list[str], years: float = 5.0) -> Bars:
    """Daily adjusted bars from Alpaca's free IEX feed."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    client = StockHistoricalDataClient(key, secret)
    request = StockBarsRequest(
        symbol_or_symbols=symbols,
        timeframe=TimeFrame.Day,
        start=datetime.now(timezone.utc) - timedelta(days=int(365 * years)),
        adjustment=Adjustment.ALL,
        feed=DataFeed.IEX,
    )
    df = client.get_stock_bars(request).df
    out: Bars = {}
    for symbol in symbols:
        if symbol not in df.index.get_level_values(0):
            continue
        frame = df.xs(symbol, level=0)[COLUMNS].copy()
        frame.index = pd.to_datetime(frame.index).tz_convert("America/New_York").normalize().tz_localize(None)
        out[symbol] = frame[~frame.index.duplicated(keep="last")].sort_index()
    return out


def synthetic_bars(symbols: list[str], days: int = 1500, seed: int = 7) -> Bars:
    """Random-walk prices with regime changes, used for tests and offline demos.

    Each symbol alternates between trending and choppy regimes so every
    strategy type has something to find. It is not a model of real markets.
    """
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2018-01-02", periods=days)
    market = rng.normal(0.0003, 0.009, days)
    out: Bars = {}
    for i, symbol in enumerate(symbols):
        drift = np.zeros(days)
        regime_len = rng.integers(60, 200)
        pos = 0
        while pos < days:
            drift[pos : pos + regime_len] = rng.choice([-0.0012, 0.0, 0.0006, 0.0012])
            pos += regime_len
            regime_len = rng.integers(60, 200)
        idio = rng.normal(0, 0.012 + 0.002 * (i % 4), days)
        # Some short-term mean reversion so dip-buying can work in places.
        rets = drift + 0.8 * market + idio
        rets[1:] -= 0.08 * idio[:-1]
        close = 100 * np.exp(np.cumsum(rets))
        spread = np.abs(rng.normal(0, 0.008, days))
        open_ = close * (1 + rng.normal(0, 0.003, days))
        high = np.maximum(open_, close) * (1 + spread)
        low = np.minimum(open_, close) * (1 - spread)
        volume = rng.integers(1_000_000, 5_000_000, days)
        out[symbol] = pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=index
        )
    return out


def closes(bars: Bars) -> pd.DataFrame:
    return pd.DataFrame({s: b["close"] for s, b in bars.items()}).sort_index()


def truncate(bars: Bars, end) -> Bars:
    return {s: b.loc[:end] for s, b in bars.items()}
