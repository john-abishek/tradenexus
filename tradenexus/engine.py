"""The decision pipeline shared by live trading and backtests:

    bars -> strategy signals -> strategy track records -> ensemble weights
         -> blended conviction -> volatility sizing -> risk throttle -> targets
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from . import indicators as ind
from .config import Settings
from .data import Bars, closes
from .learner import EnsembleView, Signals, combine, compute_signals, ensemble_weights, strategy_returns
from .risk import Throttle, size_positions, throttle
from .state import BotState
from .strategies import build


@dataclass
class Decision:
    as_of: pd.Timestamp
    targets: pd.Series
    conviction: pd.Series
    ensemble: EnsembleView
    throttle: Throttle
    strategy_returns: pd.DataFrame
    signals_today: dict[str, pd.Series]


def latest_vols(close: pd.DataFrame, at=None) -> pd.Series:
    vols = close.pct_change().rolling(20, min_periods=20).std() * (ind.TRADING_DAYS**0.5)
    return vols.loc[:at].iloc[-1] if at is not None else vols.iloc[-1]


def with_regime(th: Throttle, close: pd.DataFrame, at: pd.Timestamp, limits) -> Throttle:
    """Apply the market regime filter: less exposure while SPY (or, without
    SPY, the equal-weight universe) is below its 200-day average."""
    cut = getattr(limits, "regime_cut", 1.0)
    if cut >= 1.0 or th.multiplier == 0:
        return th
    if "SPY" in close:
        mkt = close["SPY"].loc[:at].dropna()
    else:
        mkt = (1 + close.loc[:at].pct_change().mean(axis=1).fillna(0)).cumprod()
    if len(mkt) < 200 or mkt.iloc[-1] >= mkt.tail(200).mean():
        return th
    return Throttle(th.multiplier * cut, th.reasons + [f"market below its 200-day average: exposure x{cut:g}"])


def targets_for_day(
    signals: Signals,
    history: pd.DataFrame,
    close: pd.DataFrame,
    at: pd.Timestamp,
    settings: Settings,
    th: Throttle,
    paused: set[str],
) -> tuple[pd.Series, pd.Series, EnsembleView, dict[str, pd.Series]]:
    view = ensemble_weights(history.loc[:at], settings.learning, paused)
    today = {name: df.loc[at] for name, df in signals.items()}
    conviction = combine(today, view.weights)
    weights = size_positions(conviction, latest_vols(close, at), settings.risk) * th.multiplier
    return weights[weights > 1e-4], conviction, view, today


def decide(bars: Bars, state: BotState, settings: Settings, equity: float) -> Decision:
    strategies = build(state.params, state.strategy_specs())
    if not strategies:
        raise RuntimeError("No strategies are enabled.")
    signals = compute_signals(bars, strategies)
    close = closes(bars)
    history = strategy_returns(signals, close)
    at = close.index[-1]
    th = throttle(
        equity=equity,
        peak_equity=max(state.peak_equity, equity),
        last_equity=state.last_equity,
        limits=settings.risk,
        ai_multiplier=state.ai_risk_multiplier,
        halt=settings.halt or state.halted,
    )
    th = with_regime(th, close, at, settings.risk)
    targets, conviction, view, today = targets_for_day(
        signals, history, close, at, settings, th, state.active_pauses(at.date().isoformat())
    )
    return Decision(at, targets, conviction, view, th, history, today)
