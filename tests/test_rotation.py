import numpy as np
import pandas as pd

from tradenexus.data import synthetic_bars
from tradenexus.strategies import Rotation

SYMS = ["SPY", "QQQ", "XLK", "XLE", "TLT", "GLD", "EEM", "IWM"]


def test_holds_at_most_top_n_and_only_changes_at_month_starts():
    bars = synthetic_bars(SYMS, days=900, seed=12)
    expo = Rotation(top=3).exposure_all(bars)
    assert expo.sum(axis=1).max() <= 3
    assert (expo.sum(axis=1) > 0).any()
    changed = expo.diff().abs().sum(axis=1) > 0
    months = expo.index.to_period("M")
    starts = pd.Series(months, index=expo.index) != pd.Series(months, index=expo.index).shift()
    assert not (changed & ~starts).iloc[1:].any()


def test_no_lookahead_across_symbols():
    bars = synthetic_bars(SYMS, days=900, seed=13)
    strat = Rotation(top=3)
    before = strat.exposure_all(bars)
    cut = 650
    shocked = {s: b.copy() for s, b in bars.items()}
    shocked["XLE"].iloc[cut:, :4] *= np.linspace(0.5, 3.0, len(bars["XLE"]) - cut)[:, None]
    pd.testing.assert_frame_equal(before.iloc[:cut], strat.exposure_all(shocked).iloc[:cut])


def test_picks_do_not_depend_on_where_history_starts():
    """Live trading reloads a moving window of history every day; the picks
    for a given day must match the backtest's."""
    bars = synthetic_bars(SYMS, days=900, seed=14)
    strat = Rotation(top=3)
    full = strat.exposure_all(bars)
    later = strat.exposure_all({s: b.iloc[37:] for s, b in bars.items()})
    tail = full.index[-300:]
    pd.testing.assert_frame_equal(full.loc[tail], later.loc[tail])


def test_skips_symbols_in_a_downtrend():
    idx = pd.bdate_range("2023-01-02", periods=400)
    up = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "volume": 1.0,
                       "close": np.linspace(100, 200, 400)}, index=idx)
    down = up.assign(close=np.linspace(200, 100, 400))
    expo = Rotation(top=5).exposure_all({"UP": up, "DOWN": down})
    assert expo["UP"].iloc[-1] == 1.0 and expo["DOWN"].sum() == 0


def test_dip_rotation_holds_biggest_dips_in_uptrends_only():
    from tradenexus.strategies import DipRotation

    bars = synthetic_bars(SYMS, days=700, seed=21)
    strat = DipRotation(top=2, lookback=5)
    expo = strat.exposure_all(bars)
    assert expo.sum(axis=1).max() <= 2
    close = pd.DataFrame({s: b["close"] for s, b in bars.items()})
    move = close.pct_change(5)
    trend = close > close.rolling(200).mean()
    held = expo > 0
    assert held.values.any()
    assert (move.values[held.values] < 0).all()  # only dips
    assert trend.values[held.values].all()  # only uptrends
    # The held names are the biggest dips among eligible ones.
    d = expo.index[-1]
    eligible = move.loc[d].where(trend.loc[d] & (move.loc[d] < 0)).dropna().sort_values()
    assert set(expo.columns[expo.loc[d] > 0]) == set(eligible.index[:2])


def test_dip_rotation_no_lookahead_across_symbols():
    from tradenexus.strategies import DipRotation

    bars = synthetic_bars(SYMS, days=700, seed=22)
    strat = DipRotation()
    before = strat.exposure_all(bars)
    shocked = {s: b.copy() for s, b in bars.items()}
    shocked["QQQ"].iloc[500:, :4] *= 0.7
    pd.testing.assert_frame_equal(before.iloc[:500], strat.exposure_all(shocked).iloc[:500])
