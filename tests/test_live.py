from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from tradenexus.config import LiveControls
from tradenexus.live import Quote, limit_price, merge_live_bars, plan_live_orders

NOW = datetime(2026, 10, 6, 15, 0, tzinfo=timezone.utc)  # 11:00 New York
TODAY = date(2026, 10, 6)


def quote(sym, price, day="2026-10-06", age_min=1):
    return Quote(sym, price, (NOW - timedelta(minutes=age_min)).isoformat(), price - 0.01, price + 0.01, day,
                 price * 0.99, price * 1.01, price * 0.98, 1e6, price * 0.995)


def history():
    idx = pd.bdate_range(end="2026-10-05", periods=5)
    frame = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1e6}, index=idx)
    return {"AAA": frame, "BBB": frame.copy()}


def test_merge_adds_live_bar_and_flags_stale():
    bars, stale = merge_live_bars(history(), {"AAA": quote("AAA", 105.0), "BBB": quote("BBB", 50.0, age_min=30)},
                                  TODAY, NOW)
    assert bars["AAA"].index[-1] == pd.Timestamp(TODAY)
    assert bars["AAA"]["close"].iloc[-1] == 105.0
    assert bars["AAA"]["high"].iloc[-1] >= 105.0
    # Stale quote: flat bar at the last close, and flagged so it isn't traded.
    assert bars["BBB"]["close"].iloc[-1] == 100.0
    assert stale == {"BBB"}


def test_merge_ignores_yesterdays_snapshot_and_replaces_partial_history_bar():
    h = history()
    h["AAA"].loc[pd.Timestamp(TODAY)] = [1, 1, 1, 1, 1]  # partial bar from the history API
    bars, stale = merge_live_bars(h, {"AAA": quote("AAA", 105.0), "BBB": quote("BBB", 99.0, day="2026-10-05")},
                                  TODAY, NOW)
    assert bars["AAA"]["close"].iloc[-1] == 105.0 and len(bars["AAA"]) == 6
    assert "BBB" in stale


def test_limit_price_rounds_through_the_market():
    assert limit_price(100.0, "buy", 10) == 100.10
    assert limit_price(100.0, "sell", 10) == 99.90
    assert limit_price(0.5, "buy", 10) == 0.5005


C = LiveControls(capital_usd=10_000, max_order_usd=2_500, max_position_pct=0.5, min_order_usd=100,
                 cooldown_minutes=60, order_type="limit", limit_collar_bps=10)


def test_orders_respect_budget_and_max_order():
    targets = pd.Series({"AAA": 0.4, "BBB": 0.2})
    prices = pd.Series({"AAA": 100.0, "BBB": 50.0})
    orders, skipped = plan_live_orders(targets, {}, prices, budget=10_000, controls=C, universe=["AAA", "BBB"],
                                       cash=50_000, now=NOW)
    by = {o.symbol: o for o in orders}
    assert by["AAA"].qty == 25 and "part 25 of 40" in by["AAA"].reason  # capped at $2,500
    assert by["BBB"].qty == 40  # $2,000, under the cap
    assert by["AAA"].limit_price == 100.10
    assert not skipped


def test_position_cap_and_untouched_outside_universe():
    c = LiveControls(**{**C.to_dict(), "max_position_pct": 0.1, "max_order_usd": 100_000})
    orders, _ = plan_live_orders(pd.Series({"AAA": 0.9}), {"MANUAL": 10}, pd.Series({"AAA": 100.0, "MANUAL": 10.0}),
                                 budget=10_000, controls=c, universe=["AAA"], cash=50_000, now=NOW)
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("AAA", "buy", 10)]


def test_small_orders_skipped_but_full_exits_always_go():
    orders, _ = plan_live_orders(pd.Series({"AAA": 0.105}), {"AAA": 10, "BBB": 1}, pd.Series({"AAA": 100.0, "BBB": 50.0}),
                                 budget=10_000, controls=C, universe=["AAA", "BBB"], cash=0, now=NOW)
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("BBB", "sell", 1)]


def test_cooldown_blocks_reversals_unless_forced():
    recent = {"AAA": ("buy", NOW - timedelta(minutes=10))}
    args = dict(budget=10_000, controls=C, universe=["AAA"], cash=0, recent_trades=recent, now=NOW)
    orders, skipped = plan_live_orders(pd.Series(dtype=float), {"AAA": 10}, pd.Series({"AAA": 100.0}), **args)
    assert orders == [] and "cooldown" in skipped[0].reason
    orders, _ = plan_live_orders(pd.Series(dtype=float), {"AAA": 10}, pd.Series({"AAA": 100.0}), force_exits=True, **args)
    assert orders[0].side == "sell"


def test_buys_limited_by_cash_and_stale_symbols_skipped():
    targets = pd.Series({"AAA": 0.2, "BBB": 0.2})
    prices = pd.Series({"AAA": 100.0, "BBB": 100.0})
    c = LiveControls(**{**C.to_dict(), "order_type": "market"})
    orders, skipped = plan_live_orders(targets, {}, prices, budget=10_000, controls=c, universe=["AAA", "BBB"],
                                       cash=1_500, stale={"BBB"}, now=NOW)
    assert [(o.symbol, o.qty) for o in orders] == [("AAA", 15)]
    assert "cash-limited" in orders[0].reason
    assert {s.symbol for s in skipped} == {"BBB"}


def test_controls_validation():
    c = LiveControls().updated({"capital_usd": 5000, "interval_minutes": 5, "order_type": "market"})
    assert c.capital_usd == 5000.0 and c.interval_minutes == 5
    for bad in ({"capital_usd": -1}, {"interval_minutes": "5"}, {"order_type": "stop"}, {"nope": 1},
                {"auto_learn": 1}, {"max_position_pct": 2}):
        with pytest.raises(ValueError):
            LiveControls().updated(bad)
    # Saved state with junk is cleaned rather than crashing.
    assert LiveControls.from_dict({"capital_usd": "x", "min_order_usd": 50}).min_order_usd == 50


def test_dotenv_reader(tmp_path, monkeypatch):
    from tradenexus.config import load_dotenv

    f = tmp_path / ".env"
    f.write_text('A_KEY=abc\nB_KEY=xyz   # a comment\nC_KEY="quoted # kept"\n# D_KEY=no\nE_KEY=\nF_KEY=set\n')
    for k in ("A_KEY", "B_KEY", "C_KEY", "D_KEY", "E_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("F_KEY", "already")
    loaded = load_dotenv(str(f))
    import os

    assert os.environ["A_KEY"] == "abc" and os.environ["B_KEY"] == "xyz" and os.environ["C_KEY"] == "quoted # kept"
    assert "D_KEY" not in os.environ and "E_KEY" not in os.environ and os.environ["F_KEY"] == "already"
    assert sorted(loaded) == ["A_KEY", "B_KEY", "C_KEY"]
