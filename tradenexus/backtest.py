"""Backtester that replays history through the same pipeline the live bot
uses, including the self-learning ensemble, the risk throttle and, optionally,
walk-forward retuning of strategy parameters."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import indicators as ind
from .config import Settings
from .data import Bars, closes, truncate
from .engine import targets_for_day, with_regime
from .learner import compute_signals, strategy_returns
from .risk import throttle
from .strategies import StrategySpec, build
from .tuner import tune

COST_BPS = 5  # assumed slippage per unit of turnover, in basis points


@dataclass
class BacktestResult:
    equity: pd.Series
    weights: pd.DataFrame
    ensemble: pd.DataFrame
    benchmark: pd.Series
    tune_log: list[dict] = field(default_factory=list)
    # Blended conviction per symbol each day (0..1), before sizing; and each
    # strategy's own exposure. Used to measure prediction accuracy.
    conviction: pd.DataFrame | None = None
    signals: dict | None = None

    def metrics(self) -> dict[str, float]:
        def stats(eq: pd.Series) -> dict[str, float]:
            rets = eq.pct_change().dropna()
            years = max(len(rets) / ind.TRADING_DAYS, 1e-9)
            return {
                "total_return": float(eq.iloc[-1] / eq.iloc[0] - 1),
                "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1),
                "sharpe": ind.sharpe(rets),
                "max_drawdown": ind.max_drawdown(eq),
                "volatility": float(rets.std() * np.sqrt(ind.TRADING_DAYS)),
            }

        bot, bench = stats(self.equity), stats(self.benchmark)
        turnover = self.weights.diff().abs().sum(axis=1)
        return {
            **{f"bot_{k}": v for k, v in bot.items()},
            **{f"benchmark_{k}": v for k, v in bench.items()},
            "avg_exposure": float(self.weights.sum(axis=1).mean()),
            "annual_turnover": float(turnover.mean() * ind.TRADING_DAYS),
        }


def backtest_report(result: BacktestResult, settings: Settings, specs: list[StrategySpec], *,
                    source: str, years: float, retune_every: int) -> dict:
    """Everything the dashboard shows about a backtest, as plain JSON."""
    from datetime import datetime, timezone

    curves = result.equity.rename("bot").to_frame().join(result.benchmark.rename("benchmark"))
    curves = curves / curves.iloc[0]  # the metrics use the same base
    params = {s.id: {**s.cls.defaults, **s.params} for s in specs}
    for entry in result.tune_log:
        params[entry["strategy"]] = entry["params"]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "benchmark": "SPY",
        "universe": settings.universe,
        "years": years,
        "retune_every": retune_every,
        "period": {"start": str(curves.index[0].date()), "end": str(curves.index[-1].date())},
        "metrics": {k: round(v, 6) for k, v in result.metrics().items()},
        "series": {
            "dates": [str(d.date()) for d in curves.index],
            "bot": [round(v, 6) for v in curves["bot"]],
            "benchmark": [round(v, 6) for v in curves["benchmark"]],
        },
        "avg_weights": {k: round(v, 4) for k, v in result.ensemble.mean().items()},
        "strategies": {
            s.id: {"type": s.type, "title": s.display, "description": s.cls.description, "slot": s.slot,
                   "defaults": s.cls.defaults, "params": params[s.id]}
            for s in specs if s.enabled
        },
        "tune_log": result.tune_log,
    }


def run_backtest(
    bars: Bars,
    settings: Settings | None = None,
    params: dict[str, dict] | None = None,
    start_after: int = 300,
    retune_every: int | None = None,
    benchmark: str = "SPY",
    specs: list[StrategySpec] | None = None,
) -> BacktestResult:
    settings = settings or Settings()
    params = dict(params or {})
    close = closes(bars)
    rets = close.pct_change().fillna(0.0)
    dates = close.index[start_after:]

    # Signals are causal, so a parameter change at date d can be applied by
    # splicing in the new parameters' signals from d onward.
    signals = compute_signals(bars, build(params, specs))
    tune_log: list[dict] = []
    if retune_every:
        for i in range(0, len(dates), retune_every):
            if i == 0:
                continue
            d = dates[i]
            results = tune(truncate(bars, d), params, settings.learning, specs)
            changed = [r for r in results if r.changed]
            for r in changed:
                params[r.strategy] = r.best
                tune_log.append({"date": str(d.date()), "strategy": r.strategy, "params": r.best,
                                 "score": round(r.best_score, 3), "previous": round(r.current_score, 3)})
            if changed:
                fresh = compute_signals(bars, build(params, specs))
                for name in signals:
                    signals[name].loc[d:] = fresh[name].loc[d:]
    history = strategy_returns(signals, close)

    equity = 1.0
    peak = 1.0
    last_equity = None
    prev_w = pd.Series(0.0, index=close.columns)
    eq_path, w_path, ens_path, conv_path = [], [], [], []
    for i, d in enumerate(dates[:-1]):
        th = with_regime(throttle(equity, peak, last_equity, settings.risk), close, d, settings.risk)
        w, conv, view, _ = targets_for_day(signals, history, close, d, settings, th, set())
        conv_path.append(conv.rename(d))
        w = w.reindex(close.columns).fillna(0.0)
        # Same no-trade band as live order planning: skip small adjustments,
        # but always allow a full exit.
        small = ((w - prev_w).abs() < settings.risk.min_trade) & (w > 0)
        w = w.where(~small, prev_w)
        nxt = dates[i + 1]
        cost = (w - prev_w).abs().sum() * COST_BPS / 10_000
        last_equity = equity
        equity *= 1 + float((w * rets.loc[nxt]).sum()) - cost
        peak = max(peak, equity)
        prev_w = w
        eq_path.append((nxt, equity))
        w_path.append(w.rename(d))
        ens_path.append(pd.Series(view.weights, name=d))

    equity_s = pd.Series(dict(eq_path))
    bench_close = close[benchmark] if benchmark in close else close.mean(axis=1)
    bench = bench_close.loc[equity_s.index] / bench_close.loc[equity_s.index[0]] * equity_s.iloc[0]
    return BacktestResult(
        equity=equity_s,
        weights=pd.DataFrame(w_path),
        ensemble=pd.DataFrame(ens_path),
        benchmark=bench,
        tune_log=tune_log,
        conviction=pd.DataFrame(conv_path).reindex(columns=close.columns).fillna(0.0),
        signals=signals,
    )
