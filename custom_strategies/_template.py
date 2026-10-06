"""Template for your own strategy.

Copy this file to a new name in this folder WITHOUT the leading underscore
(files starting with "_" are ignored), change the class, and restart the
service. The strategy then shows up under Strategies -> Add strategy.

Rules every strategy follows:
- ``exposure(bars)`` gets one symbol's daily bars (a DataFrame indexed by date
  with open, high, low, close, volume) and returns a Series on the same index
  with values between 0 (no position) and 1 (fully in).
- The value for day t may only use data up to and including day t. Never use
  ``shift(-n)`` or anything that looks into the future; the backtest would be
  fiction. Run ``pytest`` after adding a strategy: it checks every strategy in
  the catalog for look-ahead.
- During market hours, the live service passes today's bar built from real-time
  prices, so "today's close" is the latest trade.
- ``defaults`` are the starting settings, ``param_grid`` the values nightly
  learning may try. Use ints for whole-number settings and floats otherwise.
"""

import pandas as pd

from tradenexus import indicators as ind
from tradenexus.strategies import Strategy


class RsiPullback(Strategy):
    name = "rsi_pullback"  # unique, lowercase letters, digits and _
    title = "RSI pullback"
    description = "Buy when RSI dips below a level while price is above its long average; sell when RSI recovers."
    defaults = {"rsi_n": 14, "buy_below": 35, "sell_above": 55, "trend": 200}
    param_grid = {"buy_below": [30, 35, 40], "sell_above": [50, 55, 60]}

    def valid(self) -> bool:
        return self.params["buy_below"] < self.params["sell_above"]

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        p = self.params
        close = bars["close"]
        r = ind.rsi(close, p["rsi_n"])
        uptrend = close > ind.sma(close, p["trend"])
        out, holding = [], False
        for rv, up in zip(r, uptrend):
            if holding and (rv > p["sell_above"] or not up):
                holding = False
            elif not holding and rv < p["buy_below"] and up:
                holding = True
            out.append(1.0 if holding else 0.0)
        return pd.Series(out, index=bars.index)
