"""Walk-forward parameter retuning.

Periodically each strategy tries every parameter set in its grid on recent
history. A new set only replaces the current one when it scores better on
both the older training stretch and the most recent validation stretch, by a
clear margin. Requiring both guards against fitting noise.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from . import indicators as ind
from .config import LearningConfig
from .data import closes as closes_of
from .learner import strategy_returns
from .strategies import StrategySpec, default_specs


@dataclass
class TuneResult:
    strategy: str
    current: dict
    current_score: float
    best: dict
    best_score: float
    changed: bool


WARMUP = 250


def _score(cls, params: dict, bars, close: pd.DataFrame, valid_days: int) -> tuple[float, float]:
    strat = cls(**params)
    signals = {"s": pd.DataFrame({s: strat.exposure(b) for s, b in bars.items()}).fillna(0.0)}
    rets = strategy_returns(signals, close)["s"]
    train, valid = rets.iloc[WARMUP:-valid_days], rets.iloc[-valid_days:]
    return ind.sharpe(train), ind.sharpe(valid)


def tune(bars, current_params: dict[str, dict], cfg: LearningConfig,
         specs: list[StrategySpec] | None = None) -> list[TuneResult]:
    """Retune every enabled strategy. Results are keyed by spec id."""
    days = int(cfg.tune_years * 252)
    # Keep 250 extra days so long lookbacks are warmed up before scoring.
    bars = {s: b.tail(days + WARMUP) for s, b in bars.items()}
    close = closes_of(bars)
    results = []
    for spec in default_specs() if specs is None else specs:
        if not spec.enabled:
            continue
        name, cls = spec.id, spec.cls
        current = {**cls.defaults, **spec.params, **current_params.get(name, {})}
        cur_train, cur_valid = _score(cls, current, bars, close, cfg.tune_validation_days)
        current_score = min(cur_train, cur_valid)
        best, best_score = current, current_score
        for combo in cls.grid():
            candidate = {**current, **combo}
            if candidate == current:
                continue
            tr, va = _score(cls, candidate, bars, close, cfg.tune_validation_days)
            score = min(tr, va)
            if score > best_score:
                best, best_score = candidate, score
        changed = best is not current and best_score > current_score + cfg.tune_margin
        results.append(
            TuneResult(name, current, current_score, best if changed else current, best_score, changed)
        )
    return results
