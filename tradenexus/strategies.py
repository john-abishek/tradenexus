"""Trading strategies.

Each strategy turns one symbol's bars into an exposure series between 0 (no
position) and 1 (full position). The value at date t is decided with data up
to the close of t and is held over the next day, so nothing looks ahead.
The bot is long-only: it never shorts.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import asdict, dataclass, field
from typing import ClassVar

import numpy as np
import pandas as pd

from . import indicators as ind


class Strategy:
    # ``name`` is the strategy type. An instance built from a StrategySpec gets
    # an instance-level ``name`` equal to the spec id, so two configured copies
    # of one type keep separate track records.
    name: ClassVar[str]
    title: ClassVar[str] = ""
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


def _pooled_features(close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Features for every symbol and day (dates x symbols), all causal:
    momentum, short-term reversal, trend distance, volatility, the symbol's
    rank against the rest of the universe, and the market backdrop."""
    ret = close.pct_change()
    f = {
        "ret_1": ret,
        "ret_5": close.pct_change(5),
        "ret_20": close.pct_change(20),
        "ret_60": close.pct_change(60),
        "ret_120": close.pct_change(120),
        "rsi_2": close.apply(lambda c: ind.rsi(c, 2)) / 100 - 0.5,
        "rsi_14": close.apply(lambda c: ind.rsi(c, 14)) / 100 - 0.5,
        "dist_sma20": close / close.rolling(20, min_periods=20).mean() - 1,
        "dist_sma50": close / close.rolling(50, min_periods=50).mean() - 1,
        "dist_sma200": close / close.rolling(200, min_periods=200).mean() - 1,
        "vol_20": ret.rolling(20, min_periods=20).std() * np.sqrt(ind.TRADING_DAYS),
        "vol_ratio": ret.rolling(10, min_periods=10).std() / ret.rolling(60, min_periods=60).std() - 1,
    }
    if close.shape[1] >= 3:
        for k in ("ret_5", "ret_20", "ret_60", "dist_sma50", "rsi_2"):
            f[k + "_rank"] = f[k].rank(axis=1, pct=True) - 0.5
    # Market backdrop: SPY if it's in the universe, else an equal-weight index.
    mkt = close["SPY"] if "SPY" in close else (1 + ret.mean(axis=1).fillna(0)).cumprod()
    backdrop = {
        "mkt_ret20": mkt.pct_change(20),
        "mkt_dist200": mkt / mkt.rolling(200, min_periods=200).mean() - 1,
        "mkt_vol20": mkt.pct_change().rolling(20, min_periods=20).std() * np.sqrt(ind.TRADING_DAYS),
    }
    for name, s in backdrop.items():
        f[name] = pd.DataFrame({c: s for c in close.columns}, index=close.index)
    return f


class PooledModel(Strategy):
    """One model for the whole universe.

    Every ``retrain_every`` days it refits a logistic regression on the last
    ``train_window`` days of every symbol at once (about 20x the data the
    per-symbol model gets), predicting whether each symbol rises over the next
    ``horizon`` days. Labels are only used once they are known.
    """

    name = "pooled"
    title = "Cross-sectional model"
    description = ("One model trained on every symbol together, using momentum, dips, trend, volatility, "
                   "relative strength and the market backdrop to predict the next week's direction.")
    # relative = 1 predicts "beats the median symbol" instead of "goes up",
    # which takes the market's drift out of the label.
    defaults = {"train_window": 756, "retrain_every": 21, "horizon": 5, "threshold": 0.55, "l2": 0.01, "relative": 0}
    param_grid = {"threshold": [0.52, 0.55, 0.58], "l2": [0.01, 0.1]}

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        return self.exposure_all({"_": bars})["_"]

    def exposure_all(self, bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        close = pd.DataFrame({s: b["close"] for s, b in bars.items()}).sort_index()
        feats = _pooled_features(close)
        future = close.shift(-p["horizon"])
        if p["relative"] and close.shape[1] >= 3:
            fwd = future / close - 1
            label = fwd.gt(fwd.median(axis=1), axis=0).astype(float).where(fwd.notna())
        else:
            label = (future > close).astype(float).where(future.notna() & close.notna())
        x_all = np.stack([feats[n].to_numpy(dtype=float) for n in feats], axis=-1)  # T x N x F
        y_all = label.to_numpy(dtype=float)
        n_days, n_sym, n_feat = x_all.shape
        out = np.zeros((n_days, n_sym))
        w = mu = sd = None
        min_rows = 200
        for t in range(n_days):
            if t % p["retrain_every"] == 0:
                end = t - p["horizon"]  # last day whose label is known at t
                start = max(0, end - p["train_window"] + 1)
                if end >= start + 125:
                    xs = x_all[start:end + 1].reshape(-1, n_feat)
                    ys = y_all[start:end + 1].reshape(-1)
                    ok = ~np.isnan(xs).any(axis=1) & ~np.isnan(ys)
                    if ok.sum() >= min_rows:
                        xs, ys = xs[ok], ys[ok]
                        mu, sd = xs.mean(axis=0), xs.std(axis=0) + 1e-9
                        w = _fit_logistic(np.c_[np.ones(len(xs)), (xs - mu) / sd], ys, p["l2"])
            if w is None:
                continue
            xt = x_all[t]
            ok = ~np.isnan(xt).any(axis=1)
            z = np.c_[np.ones(n_sym), (np.nan_to_num(xt) - mu) / sd] @ w
            prob = 1 / (1 + np.exp(-np.clip(z, -30, 30)))
            expo = np.where(prob >= p["threshold"], np.clip((prob - p["threshold"]) / 0.05 + 0.5, 0, 1), 0.0)
            out[t] = np.where(ok, expo, 0.0)
        return pd.DataFrame(out, index=close.index, columns=close.columns)


class Rotation(Strategy):
    """Cross-sectional momentum rotation.

    On the first trading day of each month (a calendar anchor, so live and
    backtest pick on the same days) it ranks the universe by momentum: the
    average of the 3-, 6- and 12-month returns, skipping the latest ``skip``
    days, which tend to reverse. It holds the ``top`` names that are also above
    their ``trend``-day average, until the next month. Unlike the other
    strategies it is selective: it owns a few symbols, not most.
    """

    name = "rotation"
    title = "Momentum rotation"
    description = ("Every month, hold the few symbols with the strongest 3-12 month momentum "
                   "that are also in an uptrend; skip the rest.")
    defaults = {"top": 5, "skip": 21, "trend": 200}
    param_grid = {"top": [3, 5, 8], "skip": [0, 21]}

    def valid(self) -> bool:
        p = self.params
        return p["top"] >= 1 and 0 <= p["skip"] < 63

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        return self.exposure_all({"_": bars})["_"]

    def exposure_all(self, bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        close = pd.DataFrame({s: b["close"] for s, b in bars.items()}).sort_index()
        lagged = close.shift(p["skip"])
        score = sum(lagged / close.shift(p["skip"] + n) - 1 for n in (63, 126, 252)) / 3
        uptrend = close > close.rolling(p["trend"], min_periods=p["trend"]).mean()
        eligible = score.where(uptrend & (score > 0))
        out = np.zeros(close.shape)
        holding = np.zeros(close.shape[1], dtype=bool)
        sc, el = score.to_numpy(), eligible.to_numpy()
        months = close.index.year * 12 + close.index.month
        for t in range(len(close)):
            if t == 0 or months[t] != months[t - 1]:
                row = el[t]
                ok = ~np.isnan(row)
                holding = np.zeros(close.shape[1], dtype=bool)
                if ok.any():
                    ranked = np.argsort(-np.where(ok, row, -np.inf))[: min(p["top"], int(ok.sum()))]
                    holding[ranked] = True
            if np.isnan(sc[t]).all():
                continue
            out[t] = holding
        return pd.DataFrame(out, index=close.index, columns=close.columns)


class DipRotation(Strategy):
    """Cross-sectional short-term reversal.

    Each day it holds the ``top`` symbols that fell the most over the last
    ``lookback`` days, among those still above their ``trend``-day average
    (a dip in an uptrend, not a falling knife). Short-term losers among
    liquid assets tend to bounce over the next few days.
    """

    name = "dip_rotation"
    title = "Dip rotation"
    description = ("Each day, hold the few symbols in a long-term uptrend that fell the most over "
                   "the last few days; they tend to bounce.")
    defaults = {"top": 3, "lookback": 5, "trend": 200}
    param_grid = {"top": [2, 3, 5], "lookback": [3, 5, 10]}

    def valid(self) -> bool:
        return self.params["top"] >= 1 and self.params["lookback"] >= 1

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        return self.exposure_all({"_": bars})["_"]

    def exposure_all(self, bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        close = pd.DataFrame({s: b["close"] for s, b in bars.items()}).sort_index()
        move = close.pct_change(p["lookback"])
        uptrend = close > close.rolling(p["trend"], min_periods=p["trend"]).mean()
        dips = move.where(uptrend & (move < 0))
        # Rank 1 = the biggest dip; hold ranks 1..top.
        ranks = dips.rank(axis=1, method="first")
        return (ranks <= p["top"]).astype(float)


class IndexCore(Strategy):
    """Always hold the market index (SPY, or QQQ/DIA if SPY isn't in the
    universe). A core position that earns the market's return while the other
    strategies make selective picks around it."""

    name = "index_core"
    title = "Index core"
    description = "Always hold the market index, so the bot earns the market's return between its picks."
    defaults = {"level": 1.0}
    param_grid = {"level": [1.0]}
    CANDIDATES = ("SPY", "QQQ", "DIA")

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        return pd.Series(float(self.params["level"]), index=bars.index)

    def exposure_all(self, bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
        close = pd.DataFrame({s: b["close"] for s, b in bars.items()}).sort_index()
        out = pd.DataFrame(0.0, index=close.index, columns=close.columns)
        core = next((s for s in self.CANDIDATES if s in close), close.columns[0])
        out[core] = float(self.params["level"])
        return out.where(close.notna(), 0.0)


def exposures(strategy: "Strategy", bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """A strategy's exposure for every symbol (dates x symbols). Strategies
    that look across the whole universe implement ``exposure_all``."""
    if hasattr(strategy, "exposure_all"):
        df = strategy.exposure_all(bars)
    else:
        df = pd.DataFrame({sym: strategy.exposure(b) for sym, b in bars.items()})
    return df.sort_index().fillna(0.0)


class MACDTrend(Strategy):
    name = "macd"
    title = "MACD trend"
    description = "Hold while the MACD line is above its signal line and price is above its long average."
    defaults = {"fast": 12, "slow": 26, "signal": 9, "trend": 200}
    param_grid = {"fast": [8, 12], "slow": [21, 26], "trend": [100, 200]}

    def valid(self) -> bool:
        return self.params["fast"] < self.params["slow"]

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        p, close = self.params, bars["close"]
        macd = ind.ema(close, p["fast"]) - ind.ema(close, p["slow"])
        signal = macd.ewm(span=p["signal"], adjust=False, min_periods=p["signal"]).mean()
        return ((macd > signal) & (close > ind.sma(close, p["trend"]))).astype(float)


class BollingerReversion(Strategy):
    name = "bollinger"
    title = "Bollinger reversion"
    description = "Buy closes below the lower Bollinger band while the long-term trend is up; sell back at the middle band."
    defaults = {"n": 20, "k": 2.0, "max_hold": 10}
    param_grid = {"n": [10, 20], "k": [1.5, 2.0, 2.5]}

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        p = self.params
        c = bars["close"]
        mid = ind.sma(c, p["n"])
        lower = (mid - p["k"] * c.rolling(p["n"], min_periods=p["n"]).std()).to_numpy()
        mid, trend, close = mid.to_numpy(), ind.sma(c, 200).to_numpy(), c.to_numpy()
        out = np.zeros(len(close))
        holding, held = False, 0
        for t in range(len(close)):
            if np.isnan(lower[t]) or np.isnan(trend[t]):
                continue
            if holding:
                held += 1
                if close[t] >= mid[t] or held >= p["max_hold"] or close[t] < trend[t] * 0.95:
                    holding = False
            elif close[t] < lower[t] and close[t] > trend[t]:
                holding, held = True, 0
            out[t] = 1.0 if holding else 0.0
        return pd.Series(out, index=bars.index)


class Momentum(Strategy):
    name = "momentum"
    title = "Momentum"
    description = "Hold what has risen over the past months, skipping the most recent weeks, which tend to reverse."
    defaults = {"lookback": 126, "skip": 21, "threshold": 0.0}
    param_grid = {"lookback": [63, 126, 252], "skip": [0, 21]}

    def valid(self) -> bool:
        return 0 <= self.params["skip"] < self.params["lookback"]

    def exposure(self, bars: pd.DataFrame) -> pd.Series:
        p, close = self.params, bars["close"]
        past = close.shift(p["skip"]) / close.shift(p["lookback"]) - 1
        return (past > p["threshold"]).astype(float)


TrendFollowing.title = "Trend"
MeanReversion.title = "Mean reversion"
Breakout.title = "Breakout"
LearnedModel.title = "Learned model"

BUILTIN = (TrendFollowing, MeanReversion, Breakout, LearnedModel, MACDTrend, BollingerReversion, Momentum, PooledModel,
           Rotation, DipRotation, IndexCore)

# Every strategy type that can be configured: built-ins plus custom plugins.
CATALOG: dict[str, type[Strategy]] = {cls.name: cls for cls in BUILTIN}
# Older name for the catalog, kept for code that imports it.
REGISTRY = CATALOG
# The bot's factory strategy set, in colour-slot order: "accurate mode". On
# three unseen years (2023-2026) its picks beat chance over the next week in
# 2 of 3 years (+2.5 points on average, rank IC 0.04), measured against each
# symbol's own up-rate; the original four were below chance at every horizon
# (see `python -m tradenexus experiment`). A modest, uneven edge.
DEFAULT_TYPES = ("mean_reversion", "index_core")

# One-click setups: strategy set plus the sizing that goes with it.
PRESETS = {
    "accurate": {
        "title": "Accurate mode",
        "description": "Buy sharp dips in uptrending symbols around a core index position. "
                       "Its picks beat chance over the next week in 2 of 3 unseen test years; about 14% a year.",
        "types": ("mean_reversion", "index_core"),
        "controls": {"size_by_active": True, "max_index_pct": 0.6, "regime_cut": 1.0},
    },
    "original": {
        "title": "Original four",
        "description": "Trend, mean reversion, breakout and the learned model, sized across the whole universe. "
                       "Higher returns in the 2023-26 bull market, but its picks were no better than chance.",
        "types": ("mean_reversion", "learned", "trend", "breakout"),
        "controls": {"size_by_active": False, "max_index_pct": 0.15, "regime_cut": 1.0},
    },
}
# The dashboard has eight validated series colours; one per strategy.
MAX_STRATEGIES = 8

ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


@dataclass
class StrategySpec:
    """One configured strategy: a type from the catalog plus its settings."""

    id: str
    type: str
    label: str = ""
    params: dict = field(default_factory=dict)
    enabled: bool = True
    # Colour slot in the dashboard (0-7). Stays with the strategy for life.
    slot: int = -1

    @property
    def cls(self) -> type[Strategy]:
        if self.type not in CATALOG:
            raise ValueError(f"unknown strategy type {self.type!r}")
        return CATALOG[self.type]

    @property
    def display(self) -> str:
        return self.label or self.cls.title or self.type

    @classmethod
    def from_dict(cls, d: dict) -> "StrategySpec":
        return cls(id=d["id"], type=d["type"], label=d.get("label", ""), params=dict(d.get("params", {})),
                   enabled=bool(d.get("enabled", True)), slot=int(d.get("slot", -1)))

    def to_dict(self) -> dict:
        return asdict(self)


def default_specs() -> list[StrategySpec]:
    return [StrategySpec(id=t, type=t, slot=i) for i, t in enumerate(DEFAULT_TYPES)]


def free_slot(specs: list[StrategySpec]) -> int:
    used = {s.slot for s in specs}
    return next(i for i in range(MAX_STRATEGIES) if i not in used)


def new_id(specs: list[StrategySpec], base: str) -> str:
    base = re.sub(r"[^a-z0-9_]+", "_", base.lower()).strip("_")[:32] or "strategy"
    if not base[0].isalpha():
        base = "s_" + base
    taken = {s.id for s in specs}
    if base not in taken:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


def specs_from_state(raw: list[dict] | None) -> list[StrategySpec]:
    """Configured strategies from saved state; the factory set when none are
    saved. Entries whose type is no longer available (a removed plugin) are
    skipped rather than breaking the bot."""
    if not raw:
        return default_specs()
    specs = [StrategySpec.from_dict(d) for d in raw if d.get("type") in CATALOG]
    for s in specs:
        if s.slot < 0 or sum(o.slot == s.slot for o in specs) > 1:
            s.slot = -1
            s.slot = free_slot(specs)
    return specs


def coerce_params(cls: type[Strategy], params: dict) -> dict:
    """Check user-supplied params against the type's defaults: known keys only,
    numbers of the right kind. Raises ValueError with a readable message."""
    out = {}
    for key, value in params.items():
        if key not in cls.defaults:
            raise ValueError(f"{cls.name} has no setting {key!r}")
        default = cls.defaults[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")
        if isinstance(default, int) and not isinstance(default, bool):
            if float(value) != int(value):
                raise ValueError(f"{key} must be a whole number")
            value = int(value)
        else:
            value = float(value)
        out[key] = value
    inst = cls(**out)
    if not inst.valid():
        raise ValueError(f"those settings aren't valid for {cls.title or cls.name}")
    return out


def make(spec: StrategySpec, tuned: dict | None = None) -> Strategy:
    inst = spec.cls(**{**spec.params, **(tuned or {})})
    inst.name = spec.id
    return inst


def build(params: dict[str, dict] | None = None, specs: list[StrategySpec] | None = None) -> list[Strategy]:
    """Instances for every enabled spec (the factory set by default), with
    tuned parameters from ``params`` (keyed by spec id) layered on top."""
    params = params or {}
    specs = default_specs() if specs is None else specs
    return [make(s, params.get(s.id)) for s in specs if s.enabled]


def param_kinds(cls: type[Strategy]) -> dict[str, str]:
    """"int" or "float" per setting, so forms know which inputs take decimals."""
    return {k: "int" if isinstance(v, int) and not isinstance(v, bool) else "float" for k, v in cls.defaults.items()}


def catalog_info() -> list[dict]:
    return [
        {
            "type": name,
            "title": cls.title or name,
            "description": getattr(cls, "description", ""),
            "defaults": cls.defaults,
            "kinds": param_kinds(cls),
            "grid": cls.param_grid,
            "builtin": cls in BUILTIN,
        }
        for name, cls in CATALOG.items()
    ]


def load_plugins(folder: str) -> list[str]:
    """Add Strategy subclasses from ``folder/*.py`` to the catalog. Files whose
    name starts with "_" are skipped. Returns a list of problems found."""
    import importlib.util
    import os

    problems: list[str] = []
    if not os.path.isdir(folder):
        return problems
    for fname in sorted(os.listdir(folder)):
        if not fname.endswith(".py") or fname.startswith("_"):
            continue
        path = os.path.join(folder, fname)
        try:
            spec = importlib.util.spec_from_file_location(f"tradenexus_plugin_{fname[:-3]}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:  # a broken plugin shouldn't stop the bot
            problems.append(f"{fname}: {exc}")
            continue
        found = [obj for obj in vars(module).values()
                 if isinstance(obj, type) and issubclass(obj, Strategy) and obj is not Strategy
                 and obj not in BUILTIN and obj.__module__ == module.__name__]
        if not found:
            problems.append(f"{fname}: no Strategy subclass found")
        for cls in found:
            name = getattr(cls, "name", None)
            if not isinstance(name, str) or not ID_RE.match(name):
                problems.append(f"{fname}: {cls.__name__}.name must be lowercase letters, digits or _")
            elif name in CATALOG and CATALOG[name] in BUILTIN:
                problems.append(f"{fname}: {name!r} clashes with a built-in strategy")
            elif not isinstance(getattr(cls, "defaults", None), dict) or not isinstance(getattr(cls, "param_grid", None), dict):
                problems.append(f"{fname}: {cls.__name__} needs `defaults` and `param_grid` dicts")
            else:
                cls.title = cls.title or name.replace("_", " ").capitalize()
                CATALOG[name] = cls
    return problems
