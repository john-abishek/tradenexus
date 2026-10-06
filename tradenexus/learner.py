"""The self-learning layer: how much each strategy is trusted.

Every strategy trades every day "on paper" inside the bot, whether or not it
gets real capital, so each one always has a fresh track record. Weights follow
recent risk-adjusted performance (a softmax over rolling Sharpe ratios), and a
strategy that keeps losing is benched until its record recovers.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import indicators as ind
from .config import LearningConfig

Signals = dict[str, pd.DataFrame]  # strategy name -> (dates x symbols) exposure


def compute_signals(bars: dict[str, pd.DataFrame], strategies) -> Signals:
    return {
        s.name: pd.DataFrame({sym: s.exposure(b) for sym, b in bars.items()}).sort_index().fillna(0.0)
        for s in strategies
    }


def strategy_returns(signals: Signals, closes: pd.DataFrame) -> pd.DataFrame:
    """Daily return of each strategy run on its own, equal weight per symbol."""
    rets = closes.pct_change()
    out = {}
    for name, expo in signals.items():
        expo = expo.reindex(index=rets.index, columns=rets.columns).fillna(0.0)
        out[name] = (expo.shift() * rets).mean(axis=1)
    return pd.DataFrame(out).iloc[1:].fillna(0.0)


@dataclass
class EnsembleView:
    weights: dict[str, float]
    scores: dict[str, float]
    benched: list[str] = field(default_factory=list)


def ensemble_weights(
    history: pd.DataFrame,
    cfg: LearningConfig,
    paused: set[str] | frozenset[str] = frozenset(),
) -> EnsembleView:
    """Weights for each strategy from its last ``cfg.score_window`` days."""
    recent = history.tail(cfg.score_window)
    scores = {name: ind.sharpe(recent[name]) for name in history.columns}
    if len(recent) < 20:
        # Too little evidence yet: trust everyone equally.
        active = [n for n in history.columns if n not in paused]
        w = {n: (1 / len(active) if n in active else 0.0) for n in history.columns}
        return EnsembleView(w, scores, [])

    benched = [n for n, s in scores.items() if s < cfg.bench_sharpe]
    active = [n for n in history.columns if n not in benched and n not in paused]
    if not active:
        return EnsembleView({n: 0.0 for n in history.columns}, scores, benched)

    logits = np.array([scores[n] for n in active]) / cfg.temperature
    w = np.exp(logits - logits.max())
    w /= w.sum()
    w = np.maximum(w, cfg.min_weight)
    w /= w.sum()
    weights = {n: 0.0 for n in history.columns}
    weights.update(dict(zip(active, w.tolist())))
    return EnsembleView(weights, scores, benched)


def combine(signals_today: dict[str, pd.Series], weights: dict[str, float]) -> pd.Series:
    """Blend each strategy's exposure per symbol by the strategy weights."""
    total = None
    for name, expo in signals_today.items():
        part = expo * weights.get(name, 0.0)
        total = part if total is None else total.add(part, fill_value=0.0)
    return total.clip(0, 1) if total is not None else pd.Series(dtype=float)
