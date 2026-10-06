"""Trading strategies.

Each strategy turns one symbol's bars into an exposure series between 0 (no
position) and 1 (full position). The value at date t is decided with data up
to the close of t and is held over the next day, so nothing looks ahead.
The bot is long-only: it never shorts.
"""

from __future__ import annotations

import itertools
from typing import ClassVar

import numpy as np
import pandas as pd

from . import indicators as ind


class Strategy:
    name: ClassVar[str]
    description: ClassVar[str]
    defaults: ClassVar[dict]
    param_grid: ClassVar[dict[str, list]]

    def __init__(self, **params):
        unknown = set(params) - set(self.defaults)
        if unknown:
            raise ValueError(f"{self.name}: unknown params {sorted(unknown)}")
        self.params = {**self.defaults, **params}

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        raise NotImplementedError

    def valid(self) -> bool:
        return True

    @classmethod
    def grid(cls) -> list[dict]:
        keys = list(cls.param_grid)
        combos = [dict(zip(keys, values)) for values in itertools.product(*cls.param_grid.values())]
        return [c for c in combos if cls(**c).valid()]


class TrendFollowing(Strategy):
    name = "trend"
    description = "Hold while the fast moving average is above the slow one and price is above the slow one."
    defaults = {"fast": 50, "slow": 200}
    param_grid = {"fast": [10, 20, 50], "slow": [100, 150, 200]}

    def valid(self) -> bool:
        return self.params["fast"] < self.params["slow"]

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        close = bars["close"]
        fast, slow = ind.sma(close, self.params["fast"]), ind.sma(close, self.params["slow"])
        return ((fast > slow) & (close > slow)).astype(float)


class MeanReversion(Strategy):
    name = "mean_reversion"
    description = "Buy sharp short-term dips in stocks that are in a long-term uptrend; sell on the bounce."
    defaults = {"rsi_n": 2, "entry": 10, "exit": 70, "max_hold": 10}
    param_grid = {"rsi_n": [2, 3], "entry": [5, 10, 15], "exit": [60, 70]}

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        close = bars["close"].to_numpy()
        r = ind.rsi(bars["close"], self.params["rsi_n"]).to_numpy()
        trend = ind.sma(bars["close"], 200).to_numpy()
        out = np.zeros(len(close))
        holding, held = False, 0
        for t in range(len(close)):
            if np.isnan(r[t]) or np.isnan(trend[t]):
                continue
            if holding:
                held += 1
                if r[t] > self.params["exit"] or held >= self.params["max_hold"] or close[t] < trend[t] * 0.95:
                    holding = False
            elif r[t] < self.params["entry"] and close[t] > trend[t]:
                holding, held = True, 0
            out[t] = 1.0 if holding else 0.0
        return pd.Series(out, index=bars.index)


class Breakout(Strategy):
    name = "breakout"
    description = "Buy when price closes above its recent high; sell when it closes below its recent low."
    defaults = {"entry": 55, "exit": 20}
    param_grid = {"entry": [20, 55, 100], "exit": [10, 20]}

    def valid(self) -> bool:
        return self.params["exit"] < self.params["entry"]

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        close = bars["close"].to_numpy()
        upper = bars["high"].rolling(self.params["entry"]).max().shift().to_numpy()
        lower = bars["low"].rolling(self.params["exit"]).min().shift().to_numpy()
        out = np.zeros(len(close))
        holding = False
        for t in range(len(close)):
            if np.isnan(upper[t]) or np.isnan(lower[t]):
                continue
            if holding and close[t] < lower[t]:
                holding = False
            elif not holding and close[t] > upper[t]:
                holding = True
            out[t] = 1.0 if holding else 0.0
        return pd.Series(out, index=bars.index)


def _features(bars: pd.DataFrame) -> pd.DataFrame:
    close = bars["close"]
    ret = close.pct_change()
    feats = pd.DataFrame(
        {
            "ret_1": ret,
            "ret_5": close.pct_change(5),
            "ret_20": close.pct_change(20),
            "ret_60": close.pct_change(60),
            "rsi_14": ind.rsi(close, 14) / 100 - 0.5,
            "dist_sma50": close / ind.sma(close, 50) - 1,
            "dist_sma200": close / ind.sma(close, 200) - 1,
            "vol_20": ind.realized_vol(close, 20),
            "vol_ratio": ind.realized_vol(close, 10) / ind.realized_vol(close, 60) - 1,
        }
    )
    return feats


def _fit_logistic(x: np.ndarray, y: np.ndarray, l2: float, steps: int = 300, lr: float = 0.5) -> np.ndarray:
    """Plain L2-regularised logistic regression by gradient descent."""
    w = np.zeros(x.shape[1])
    n = len(y)
    for _ in range(steps):
        p = 1 / (1 + np.exp(-np.clip(x @ w, -30, 30)))
        grad = x.T @ (p - y) / n + l2 * np.r_[0.0, w[1:]]
        w -= lr * grad
    return w


class LearnedModel(Strategy):
    """A model that relearns from recent data on a rolling schedule.

    Every ``retrain_every`` days it refits a logistic regression on the last
    ``train_window`` days, predicting whether the next ``horizon`` days will
    be up, and holds the stock when the predicted probability is high enough.
    """

    name = "learned"
    description = "Self-retraining model that predicts the next week's direction from price features."
    defaults = {"train_window": 504, "retrain_every": 21, "horizon": 5, "threshold": 0.55, "l2": 0.01}
    param_grid = {"threshold": [0.52, 0.55, 0.58], "l2": [0.01, 0.1]}

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        p = self.params
        feats = _features(bars)
        close = bars["close"]
        # Label for row t: did price rise over the next `horizon` days?
        # It only becomes known at t + horizon, which the training cut-off respects.
        label = (close.shift(-p["horizon"]) > close).astype(float)
        x_all = feats.to_numpy()
        y_all = label.to_numpy()
        valid = ~np.isnan(x_all).any(axis=1)
        out = np.zeros(len(close))
        w = mu = sd = None
        min_train = max(126, p["train_window"] // 2)
        for t in range(len(close)):
            if t % p["retrain_every"] == 0:
                end = t - p["horizon"]  # last row whose label is known at t
                start = max(0, end - p["train_window"])
                rows = np.arange(start, max(start, end + 1))
                rows = rows[valid[rows]] if len(rows) else rows
                if len(rows) >= min_train:
                    x = x_all[rows]
                    mu, sd = x.mean(axis=0), x.std(axis=0) + 1e-9
                    xs = np.c_[np.ones(len(rows)), (x - mu) / sd]
                    w = _fit_logistic(xs, y_all[rows], p["l2"])
            if w is None or not valid[t]:
                continue
            z = np.r_[1.0, (x_all[t] - mu) / sd]
            prob = 1 / (1 + np.exp(-np.clip(z @ w, -30, 30)))
            out[t] = float(np.clip((prob - p["threshold"]) / 0.05 + 0.5, 0, 1)) if prob >= p["threshold"] else 0.0
        return pd.Series(out, index=bars.index)


REGISTRY: dict[str, type[Strategy]] = {
    cls.name: cls for cls in (TrendFollowing, MeanReversion, Breakout, LearnedModel)
}


def build(params: dict[str, dict] | None = None) -> list[Strategy]:
    params = params or {}
    return [cls(**params.get(name, {})) for name, cls in REGISTRY.items()]
