import numpy as np
import pandas as pd
import pytest

from tradenexus.strategies import REGISTRY, build


@pytest.mark.parametrize("name", list(REGISTRY))
def test_exposure_is_between_zero_and_one(bars, name):
    expo = REGISTRY[name]().exposure(bars["SPY"])
    assert expo.index.equals(bars["SPY"].index)
    assert expo.between(0, 1).all()


@pytest.mark.parametrize("name", list(REGISTRY))
def test_no_lookahead(bars, name):
    """Changing future prices must not change any past decision."""
    b = bars["QQQ"]
    cut = 700
    strat = REGISTRY[name]()
    original = strat.exposure(b).iloc[:cut]
    future_shock = b.copy()
    future_shock.iloc[cut:, :4] *= np.linspace(0.5, 2.0, len(b) - cut)[:, None]
    shocked = strat.exposure(future_shock).iloc[:cut]
    pd.testing.assert_series_equal(original, shocked)


@pytest.mark.parametrize("name", list(REGISTRY))
def test_grid_is_valid(name):
    grid = REGISTRY[name].grid()
    assert grid
    for params in grid:
        REGISTRY[name](**params)


def test_unknown_params_rejected():
    with pytest.raises(ValueError):
        build({"mean_reversion": {"bogus": 1}})
