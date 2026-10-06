import pytest

from tradenexus.data import synthetic_bars

SYMBOLS = ["SPY", "QQQ", "XLK", "TLT", "GLD", "AAPL"]


@pytest.fixture(scope="session")
def bars():
    return synthetic_bars(SYMBOLS, days=900, seed=3)
