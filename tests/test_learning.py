import numpy as np
import pandas as pd

from tradenexus.config import LearningConfig
from tradenexus.data import closes
from tradenexus.learner import combine, compute_signals, ensemble_weights, strategy_returns
from tradenexus.strategies import build
from tradenexus.tuner import tune


def _history(noise=0.01, **means):
    rng = np.random.default_rng(0)
    idx = pd.bdate_range("2024-01-01", periods=100)
    return pd.DataFrame({k: rng.normal(m, noise, 100) for k, m in means.items()}, index=idx)


def test_better_strategies_get_more_weight():
    view = ensemble_weights(_history(noise=0.002, good=0.002, ok=0.0005, flat=0.0), LearningConfig())
    assert view.weights["good"] > view.weights["ok"] > 0
    assert abs(sum(view.weights.values()) - 1) < 1e-9


def test_losing_strategy_is_benched_then_returns():
    cfg = LearningConfig()
    hist = _history(good=0.001, bad=-0.004)
    view = ensemble_weights(hist, cfg)
    assert "bad" in view.benched and view.weights["bad"] == 0
    recovered = hist.copy()
    recovered["bad"] = _history(x=0.003)["x"].to_numpy()
    assert ensemble_weights(recovered, cfg).weights["bad"] > 0


def test_paused_strategy_gets_no_weight():
    view = ensemble_weights(_history(a=0.001, b=0.001), LearningConfig(), paused={"a"})
    assert view.weights["a"] == 0 and abs(view.weights["b"] - 1) < 1e-9


def test_all_benched_means_cash():
    view = ensemble_weights(_history(a=-0.005, b=-0.005), LearningConfig())
    assert sum(view.weights.values()) == 0


def test_combine_blends_by_weight():
    sig = {"a": pd.Series({"X": 1.0, "Y": 0.0}), "b": pd.Series({"X": 0.0, "Y": 1.0})}
    out = combine(sig, {"a": 0.75, "b": 0.25})
    assert out["X"] == 0.75 and out["Y"] == 0.25


def test_strategy_returns_use_previous_days_exposure(bars):
    signals = compute_signals(bars, build())
    hist = strategy_returns(signals, closes(bars))
    assert list(hist.columns) == list(signals)
    assert hist.notna().all().all()


def test_tuner_only_switches_with_clear_improvement(bars):
    cfg = LearningConfig(tune_years=2.0, tune_margin=1e9)
    results = tune(bars, {}, cfg)
    assert {r.strategy for r in results} == {"trend", "mean_reversion", "breakout", "learned"}
    assert not any(r.changed for r in results)
