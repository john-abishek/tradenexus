import pytest

from tradenexus.data import synthetic_bars

SYMBOLS = ["SPY", "QQQ", "XLK", "TLT", "GLD", "AAPL"]


@pytest.fixture(scope="session")
def bars():
    return synthetic_bars(SYMBOLS, days=900, seed=3)


# Custom strategies in custom_strategies/ join the catalog, so the look-ahead
# and range tests in test_strategies.py cover them too.
def pytest_configure(config):
    import os

    from tradenexus.strategies import load_plugins

    folder = os.path.join(os.path.dirname(__file__), "..", "custom_strategies")
    for problem in load_plugins(folder):
        print("custom strategy problem:", problem)
