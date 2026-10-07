import numpy as np
import pandas as pd
import pytest

from tradenexus.accuracy import PredictionLog, holdout_test, prediction_stats
from tradenexus.config import RiskLimits, Settings
from tradenexus.data import closes, synthetic_bars
from tradenexus.engine import with_regime
from tradenexus.risk import Throttle
from tradenexus.strategies import PooledModel, default_specs


def _close(days=300, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=days)
    return pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (days, 8)), axis=0)), index=idx,
                        columns=[f"S{i}" for i in range(8)])


def test_perfect_predictions_score_perfectly():
    close = _close()
    up_next = (close.shift(-1) > close).astype(float)
    st = prediction_stats(up_next, close)
    assert st["h1"]["hit_rate"] == 1.0
    assert st["h1"]["edge"] > 0.3
    assert st["h1"]["ic_mean"] > 0.5
    # Calibration (5-day returns): every held bucket did better than "not held".
    cal = {row["bucket"]: row for row in st["calibration"]}
    assert all(row["avg_return"] > cal["Not held"]["avg_return"] for b, row in cal.items() if b != "Not held")


def test_random_predictions_have_no_edge():
    close = _close(days=1500)
    rng = np.random.default_rng(7)
    noise = pd.DataFrame(rng.random(close.shape), index=close.index, columns=close.columns)
    st = prediction_stats(noise.where(noise > 0.5, 0.0), close)
    assert abs(st["h1"]["edge"]) < 0.02
    assert abs(st["h1"]["ic_mean"]) < 0.03


def test_prediction_log_scores_against_later_closes(tmp_path):
    idx = pd.bdate_range("2026-01-05", periods=10)
    close = pd.DataFrame({"A": np.linspace(100, 109, 10), "B": np.linspace(100, 91, 10)}, index=idx)
    log = PredictionLog(str(tmp_path / "p.json"))
    for i in range(8):
        day = idx[i].date().isoformat()
        log.record(day, day + "T15:00:00+00:00", "watch",
                   {"A": {"price": float(close["A"].iloc[i]), "conviction": 0.8},
                    "B": {"price": float(close["B"].iloc[i]), "conviction": 0.0}})
    again = PredictionLog(str(tmp_path / "p.json"))  # persisted
    ev = again.evaluate(close)
    assert ev["days_recorded"] == 8
    # A always rose, so holding it is right every time but shows no timing skill.
    assert ev["h1"]["days"] == 8 and ev["h1"]["hit_rate"] == 1.0 and ev["h1"]["base_rate"] == 1.0
    assert ev["h1"]["edge"] == 0.0 and ev["h1"]["market_rate"] == 0.5
    assert ev["h5"]["days"] == 5  # only days whose 5-day outcome is known (0-4 of 10)


def test_holdout_keeps_test_data_out_of_training():
    bars = synthetic_bars(["SPY", "QQQ", "TLT", "GLD"], days=1100, seed=4)
    rep = holdout_test(bars, Settings(), default_specs(), holdout_days=126)
    assert rep["train"]["end"] < rep["test"]["start"]
    assert len(rep["out_of_sample"]["curve"]["dates"]) == 126
    for key in ("in_sample", "out_of_sample"):
        assert set(rep[key]["predictions"]) >= {"h1", "h5", "calibration"}
    assert rep["verdict"]["level"] in ("good", "warning", "critical")
    assert set(rep["out_of_sample"]["strategies"]) == {"mean_reversion", "index_core"}


def test_pooled_model_has_no_lookahead_across_symbols():
    bars = synthetic_bars(["SPY", "QQQ", "XLK", "TLT", "GLD"], days=800, seed=9)
    strat = PooledModel(train_window=300, retrain_every=21)
    before = strat.exposure_all(bars)
    cut = 600
    shocked = {s: b.copy() for s, b in bars.items()}
    shocked["QQQ"].iloc[cut:, :4] *= np.linspace(0.6, 1.8, len(bars["QQQ"]) - cut)[:, None]
    after = strat.exposure_all(shocked)
    pd.testing.assert_frame_equal(before.iloc[:cut], after.iloc[:cut])
    assert before.values.min() >= 0 and before.values.max() <= 1
    assert (before.iloc[cut:] > 0).values.any()  # it does take positions


def test_regime_filter_cuts_exposure_in_a_downtrend():
    idx = pd.bdate_range("2025-01-01", periods=260)
    down = pd.DataFrame({"SPY": np.linspace(500, 400, 260), "QQQ": 100.0}, index=idx)
    up = pd.DataFrame({"SPY": np.linspace(400, 500, 260), "QQQ": 100.0}, index=idx)
    limits = RiskLimits(regime_cut=0.5)
    th = with_regime(Throttle(1.0), down, idx[-1], limits)
    assert th.multiplier == 0.5 and "200-day" in th.reasons[0]
    assert with_regime(Throttle(1.0), up, idx[-1], limits).multiplier == 1.0
    assert with_regime(Throttle(1.0), down, idx[-1], RiskLimits()).multiplier == 1.0  # off by default


def test_closes_helper_still_aligns(bars):
    assert list(closes(bars).columns) == list(bars)


@pytest.mark.parametrize("folds", [2])
def test_walk_forward_runs_each_year_separately(folds):
    from tradenexus.accuracy import walk_forward_test

    bars = synthetic_bars(["SPY", "QQQ", "TLT", "GLD"], days=1250, seed=2)
    rep = walk_forward_test(bars, Settings(), default_specs(), folds=folds, test_days=126)
    assert rep["summary"]["years"] == folds
    starts = [f["test"]["start"] for f in rep["folds"]]
    assert starts == sorted(starts)
    # Each later year's training ends where the earlier year's test begins or later.
    assert rep["folds"][1]["train"]["end"] >= rep["folds"][0]["test"]["start"]


def test_daily_breakdown_matches_the_equity_curve():
    from tradenexus.accuracy import daily_breakdown
    from tradenexus.backtest import run_backtest

    bars = synthetic_bars(["SPY", "QQQ", "TLT", "GLD"], days=700, seed=6)
    res = run_backtest(bars, Settings(), start_after=500)
    rows = daily_breakdown(res, closes(bars))
    assert len(rows) == len(res.equity)
    compounded = np.prod([1 + r["bot"] for r in rows])
    assert compounded == pytest.approx(res.equity.iloc[-1], rel=1e-3)
    for r in rows:
        assert r["right"] <= r["picks"]
        if r["picks"]:
            assert r["hit_rate"] == pytest.approx(r["right"] / r["picks"], abs=1e-4)


def test_live_tracker_has_day_by_day_rows(tmp_path):
    idx = pd.bdate_range("2026-01-05", periods=4)
    close = pd.DataFrame({"A": [100, 101, 102, 103.0], "B": [100, 99, 98, 97.0]}, index=idx)
    log = PredictionLog(str(tmp_path / "p.json"))
    for i in range(4):
        day = idx[i].date().isoformat()
        log.record(day, day, "paper", {"A": {"price": close["A"].iloc[i], "conviction": 0.9},
                                       "B": {"price": close["B"].iloc[i], "conviction": 0.4}})
    daily = log.evaluate(close)["daily"]
    assert daily[0] == {"date": "2026-01-08", "mode": "paper", "pending": True, "picks": 2}
    scored = [d for d in daily if not d.get("pending")]
    assert len(scored) == 3 and all(d["picks"] == 2 and d["right"] == 1 and d["hit_rate"] == 0.5 for d in scored)
    assert scored[0]["top"] == ["A", "B"]


def test_always_holding_a_steady_symbol_shows_no_skill():
    """SPY rises on more days than a typical single name; holding it every day
    must not count as predicting anything."""
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2024-01-01", periods=800)
    steady = 100 * np.exp(np.cumsum(rng.normal(0.0008, 0.006, 800)))
    noisy = 100 * np.exp(np.cumsum(rng.normal(0.0, 0.02, (800, 6)), axis=0))
    close = pd.DataFrame(np.c_[steady, noisy], index=idx, columns=["SPY"] + [f"S{i}" for i in range(6)])
    always_spy = pd.DataFrame(0.0, index=idx, columns=close.columns)
    always_spy["SPY"] = 1.0
    st = prediction_stats(always_spy, close)["h1"]
    assert st["hit_rate"] > st["market_rate"] + 0.03  # the old comparison would call this skill
    assert abs(st["edge"]) < 1e-9  # timing edge: none
