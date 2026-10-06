import pandas as pd

from tradenexus.broker import Account, plan_orders
from tradenexus.config import RiskLimits
from tradenexus.risk import size_positions, throttle

LIMITS = RiskLimits()


def test_sizing_respects_caps():
    conviction = pd.Series(1.0, index=list("ABCDEFGHIJ"))
    vols = pd.Series(0.02, index=conviction.index)  # very calm: would want huge positions
    w = size_positions(conviction, vols, LIMITS)
    assert (w <= LIMITS.max_position + 1e-12).all()
    assert w.sum() <= LIMITS.max_gross + 1e-9


def test_jumpier_stock_gets_smaller_position():
    w = size_positions(pd.Series({"CALM": 1.0, "WILD": 1.0}), pd.Series({"CALM": 0.4, "WILD": 1.2}), LIMITS)
    assert w["CALM"] > w["WILD"]


def test_throttle_levels():
    assert throttle(100, 100, 100, LIMITS).multiplier == 1.0
    assert throttle(89, 100, 89, LIMITS).multiplier == 0.5
    assert throttle(79, 100, 79, LIMITS).multiplier == 0.0
    assert throttle(96, 100, 100, LIMITS).multiplier == 0.5  # 4% daily loss
    assert throttle(100, 100, 100, LIMITS, halt=True).multiplier == 0.0


def test_ai_multiplier_can_only_reduce():
    assert throttle(100, 100, 100, LIMITS, ai_multiplier=3.0).multiplier == 1.0
    assert throttle(100, 100, 100, LIMITS, ai_multiplier=0.5).multiplier == 0.5


def test_plan_orders_sells_first_and_exits_fully():
    account = Account(equity=100_000, cash=10_000, positions={"OLD": 7, "KEEP": 100})
    prices = pd.Series({"OLD": 50.0, "KEEP": 100.0, "NEW": 200.0})
    targets = pd.Series({"KEEP": 0.1005, "NEW": 0.10})
    orders = plan_orders(targets, account, prices, min_trade=0.02)
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("OLD", "sell", 7), ("NEW", "buy", 50)]


def test_plan_orders_skips_missing_prices():
    account = Account(equity=10_000, cash=10_000, positions={})
    orders = plan_orders(pd.Series({"X": 0.5}), account, pd.Series({"X": float("nan")}), 0.01)
    assert orders == []
