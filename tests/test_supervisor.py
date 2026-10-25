from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradenexus.config import Settings
from tradenexus.data import synthetic_bars
from tradenexus.live import Quote
from tradenexus.state import LocalStore
from tradenexus.supervisor import Supervisor

NY = ZoneInfo("America/New_York")
SYMBOLS = ["SPY", "QQQ", "TLT", "GLD"]


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeBroker:
    def __init__(self, clock, equity=100_000.0, positions=None, is_open=True):
        self.clock_fn, self.equity, self.is_open = clock, equity, is_open
        self.held = dict(positions or {})
        self.placed, self.cancelled, self.closed, self._orders = [], [], [], []
        self.fail = False

    def clock(self):
        now = self.clock_fn().astimezone(NY)
        close = now.replace(hour=16, minute=0, second=0, microsecond=0)
        return {"timestamp": now, "is_open": self.is_open, "next_open": close + timedelta(hours=17, minutes=30),
                "next_close": close}

    def account_info(self):
        if self.fail:
            raise RuntimeError("network down")
        return {"equity": self.equity, "last_equity": self.equity, "cash": self.equity, "buying_power": self.equity,
                "status": "ACTIVE", "trading_blocked": False, "account_blocked": False,
                "pattern_day_trader": False, "daytrade_count": 0}

    def positions(self):
        return [{"symbol": s, "qty": q, "avg_entry_price": 100.0, "market_value": q * 100.0, "cost_basis": q * 100.0,
                 "unrealized_pl": 0.0, "unrealized_plpc": 0.0, "unrealized_intraday_pl": 0.0,
                 "current_price": 100.0, "change_today": 0.0} for s, q in self.held.items()]

    def orders(self, after=None, open_only=False):
        return [o for o in self._orders if not open_only or o["status"] == "accepted"]

    def cancel(self, oid):
        self.cancelled.append(oid)
        for o in self._orders:
            if o["id"] == oid:
                o["status"] = "canceled"

    def place(self, order, cid):
        self.placed.append((order, cid))
        oid = f"o{len(self.placed)}"
        self._orders.append({"id": oid, "client_order_id": cid, "symbol": order.symbol, "side": order.side,
                             "qty": float(order.qty), "filled_qty": 0.0, "filled_avg_price": None, "type": "limit",
                             "limit_price": order.limit_price, "status": "accepted",
                             "submitted_at": self.clock_fn(), "filled_at": None, "canceled_at": None})
        return {"id": oid, "status": "accepted"}

    def close_position(self, sym):
        self.closed.append(sym)

    def portfolio_history(self, days=30):
        return [{"date": "2026-10-05", "equity": 100_000.0, "profit_loss": 0.0, "profit_loss_pct": 0.0},
                {"date": "2026-10-06", "equity": 100_250.0, "profit_loss": 250.0, "profit_loss_pct": 0.0025}]


class FakeFeed:
    def __init__(self, history, clock):
        self.history, self.clock = history, clock

    def snapshots(self, symbols):
        now = self.clock()
        day = now.astimezone(NY).date().isoformat()
        out = {}
        for s in symbols:
            last = float(self.history[s]["close"].iloc[-1])
            out[s] = Quote(s, last * 1.01, (now - timedelta(seconds=30)).isoformat(), last, last * 1.02, day,
                           last, last * 1.02, last * 0.99, 1e6, last)
        return out


@pytest.fixture
def world(tmp_path):
    now = datetime(2026, 10, 6, 10, 30, tzinfo=NY).astimezone(timezone.utc)  # Tuesday 10:30 New York
    clock = Clock(now)
    bars = synthetic_bars(SYMBOLS, days=1100, seed=5)
    shift = pd.Timestamp("2026-10-05") - bars["SPY"].index[-1]
    history = {s: b.set_axis(b.index + shift) for s, b in bars.items()}
    settings = Settings(alpaca_key="k", alpaca_secret="s", universe=list(SYMBOLS),
                        state_path=str(tmp_path / "state.json"))
    broker = FakeBroker(clock)
    sup = Supervisor(settings, LocalStore(settings.state_path), broker=broker, feed=FakeFeed(history, clock),
                     load_history=lambda s, years: history, now=clock, data_dir=str(tmp_path))
    sup.history, sup.history_day = history, "2026-10-06"
    sup.controls = sup.controls.updated({"capital_usd": 20_000, "max_order_usd": 5_000})
    return sup, broker, clock


def test_watch_mode_sends_nothing(world):
    sup, broker, _ = world
    sup.start_trading("watch")
    summary = sup.run_check("test")
    assert broker.placed == []
    assert summary["orders"] and all(o["status"] == "not sent (watch only)" for o in summary["orders"])
    assert any("Would buy" in e["message"] for e in sup.events)


def test_paper_mode_places_tagged_orders_within_budget(world):
    sup, broker, _ = world
    sup.start_trading("paper")
    summary = sup.run_check("test")
    assert broker.placed
    assert all(cid.startswith("tnx-") for _, cid in broker.placed)
    spend = sum(o.qty * o.limit_price for o, _ in broker.placed)
    assert spend <= 20_000 * 1.01
    assert all(o.qty * o.limit_price <= 5_000 * 1.01 for o, _ in broker.placed)
    assert summary["budget"] == 20_000
    assert set(summary["strategies"]) == {"mean_reversion", "index_core"}


def test_next_check_cancels_the_bots_own_pending_orders_only(world):
    sup, broker, _ = world
    sup.start_trading("paper")
    sup.run_check("first")
    broker._orders.append({"id": "manual", "client_order_id": "my-own", "symbol": "SPY", "side": "buy", "qty": 1.0,
                           "filled_qty": 0.0, "status": "accepted", "submitted_at": None, "filled_at": None})
    pending = [o["id"] for o in broker._orders if o["client_order_id"].startswith("tnx-")]
    sup.run_check("second")
    assert set(pending) <= set(broker.cancelled) and "manual" not in broker.cancelled


def test_halt_sells_positions(world):
    sup, broker, _ = world
    broker.held = {"SPY": 10, "QQQ": 5}
    sup.start_trading("paper")
    sup.set_halt(True)
    sup.run_check("halt")
    sold = {o.symbol: o.qty for o, _ in broker.placed if o.side == "sell"}
    assert sold == {"SPY": 10, "QQQ": 5}
    assert not any(o.side == "buy" for o, _ in broker.placed)


def test_schedule_waits_for_open_delay_then_repeats(world):
    sup, broker, clock = world
    sup.controls = sup.controls.updated({"schedule": "intraday", "interval_minutes": 15, "open_delay_minutes": 5})
    clock.t = datetime(2026, 10, 6, 9, 32, tzinfo=NY).astimezone(timezone.utc)
    sup.start_trading("watch")
    sup.tick()
    assert sup.last_check is None  # still inside the open delay
    clock.t = datetime(2026, 10, 6, 9, 35, 30, tzinfo=NY).astimezone(timezone.utc)
    sup._due["clock"] = clock.t
    sup.tick()
    assert sup.last_check == clock.t
    assert sup.next_check == datetime(2026, 10, 6, 9, 50, tzinfo=NY)
    clock.t = datetime(2026, 10, 6, 15, 59, tzinfo=NY).astimezone(timezone.utc)  # inside the last 2 minutes
    sup._due["clock"] = clock.t
    before = sup.last_check
    sup.tick()
    assert sup.last_check == before


def test_market_closed_means_no_checks(world):
    sup, broker, clock = world
    broker.is_open = False
    sup.start_trading("paper")
    sup.tick()
    assert sup.last_check is None and broker.placed == []


def at(clock, sup, h, m, s=0):
    clock.t = datetime(2026, 10, 6, h, m, s, tzinfo=NY).astimezone(timezone.utc)
    sup._due["clock"] = clock.t
    sup.tick()


def test_near_close_is_the_default_and_runs_once(world):
    sup, broker, clock = world
    assert sup.controls.schedule == "near_close"
    sup.start_trading("watch")
    at(clock, sup, 10, 0)
    assert sup.last_check is None
    at(clock, sup, 15, 39)
    assert sup.last_check is None
    at(clock, sup, 15, 40)
    assert sup.last_check is not None and sup.ok_day == "2026-10-06"
    first = sup.last_check
    at(clock, sup, 15, 50)
    at(clock, sup, 15, 57)
    assert sup.last_check == first  # watch mode: no follow-up, one decision a day
    assert broker.placed == []


def test_near_close_follow_up_resends_unfilled_orders(world):
    sup, broker, clock = world
    sup.start_trading("paper")
    at(clock, sup, 15, 40)
    first_batch = len(broker.placed)
    assert first_batch and sup._followup
    assert sup.next_check == datetime(2026, 10, 6, 15, 53, tzinfo=NY)
    at(clock, sup, 15, 53)  # the fake broker never fills, so the follow-up runs
    assert len(broker.cancelled) >= first_batch  # stale orders cancelled first
    assert len(broker.placed) > first_batch
    assert any("follow-up" in (sup.last_decision or {}).get("reason", "") for _ in [0])
    at(clock, sup, 15, 56)
    assert sup.next_check is None and sup.checked_day == "2026-10-06"


def test_follow_up_skipped_when_everything_filled(world):
    sup, broker, clock = world
    sup.start_trading("paper")
    at(clock, sup, 15, 40)
    for o in broker._orders:
        o["status"] = "filled"
    placed = len(broker.placed)
    at(clock, sup, 15, 53)
    assert len(broker.placed) == placed
    assert any("Follow-up not needed" in e["message"] for e in sup.events)


def test_failed_check_is_retried_then_given_up_for_the_day(world):
    sup, broker, clock = world
    sup.start_trading("paper")
    broker.fail = True
    at(clock, sup, 15, 40)
    assert sup.failures == 1 and sup.next_check == datetime(2026, 10, 6, 15, 42, tzinfo=NY)
    at(clock, sup, 15, 42)
    at(clock, sup, 15, 44)
    assert sup.failures == 3 and sup.next_check is None
    assert sup.running  # a failed check sends nothing, so trading stays on for tomorrow
    assert any("giving up for today" in e["message"] for e in sup.events)
    assert sup.health()["level"] == "critical"


def test_retry_recovers_within_the_window(world):
    sup, broker, clock = world
    sup.start_trading("watch")
    broker.fail = True
    at(clock, sup, 15, 40)
    broker.fail = False
    at(clock, sup, 15, 42)
    assert sup.ok_day == "2026-10-06" and sup.failures == 0


def test_too_late_for_a_check_is_reported(world):
    sup, broker, clock = world
    sup.start_trading("watch")
    at(clock, sup, 15, 59)
    assert sup.last_check is None
    assert any("No check completed today" in e["message"] for e in sup.events)


def test_failing_price_feed_backs_off(world):
    sup, broker, clock = world

    class Down:
        def snapshots(self, symbols):
            raise RuntimeError("429 too many requests")

    sup.feed = Down()
    waits = []
    for _ in range(4):
        sup._refresh_quotes(5)
        waits.append((sup._due["quotes"] - clock.t).total_seconds())
    assert waits == sorted(waits) and waits[-1] > waits[0] * 4


def test_rejected_keys_back_off_and_say_so(world):
    import time

    sup, broker, clock = world

    def rejected(settings, years):
        raise RuntimeError("<html><head><title>401 Authorization Required</title></head></html>")

    sup._load_history, sup.history_day = rejected, None
    for _ in range(20):  # many ticks in the same second must not restart the download
        sup.tick()
        for _ in range(100):
            if not sup._job_running("history"):
                break
            time.sleep(0.01)
    failures = [e for e in sup.events if "History failed" in e["message"]]
    assert len(failures) == 1 and "<html>" not in failures[0]["message"]
    assert "rejected your API keys" in failures[0]["message"]
    assert "keys_rejected" in [i["code"] for i in sup.health()["issues"]]
    assert sup._due["history"] > clock.t


def test_close_all_only_touches_the_universe(world):
    sup, broker, _ = world
    broker.held = {"SPY": 3, "TSLA": 2}
    sup.start_trading("paper")
    out = sup.close_all()
    assert out["closed"] == ["SPY"] and broker.closed == ["SPY"] and not sup.running


def test_presets_switch_strategies_and_sizing(world):
    sup, _, _ = world
    info = sup.strategies_info()
    assert info["preset"] == "accurate" and {p["name"] for p in info["presets"]} == {"accurate", "original"}
    assert sup.settings.risk.size_by_active and sup.settings.risk.max_index_position == 0.6
    out = sup.apply_preset("original")
    assert [s.id for s in sup.state.strategy_specs()] == ["mean_reversion", "learned", "trend", "breakout"]
    assert not sup.settings.risk.size_by_active and sup.settings.risk.max_index_position == 0.15
    assert sup.strategies_info()["preset"] == "original"
    assert out["snapshot"] in [s["name"] for s in sup.list_snapshots()]
    sup.add_strategy({"type": "macd"})
    assert sup.strategies_info()["preset"] is None  # customised
    with pytest.raises(KeyError):
        sup.apply_preset("nope")


def test_accurate_mode_holds_a_real_index_core(world):
    sup, broker, _ = world
    sup.start_trading("paper")
    sup.run_check("core")
    spy = [o for o, _ in broker.placed if o.symbol == "SPY" and o.side == "buy"]
    # The index core may exceed the 15% single-symbol cap (budget $20k, max order $5k).
    assert spy and spy[0].qty * spy[0].limit_price > 0.15 * 20_000


def test_strategy_management_and_revert(world, tmp_path):
    sup, _, _ = world
    sup.apply_preset("original")
    added = sup.add_strategy({"type": "macd", "label": "MACD fast", "params": {"fast": 8, "slow": 21}})
    assert added["id"] == "macd_fast" and added["slot"] == 4
    with pytest.raises(ValueError):
        sup.add_strategy({"type": "macd", "params": {"fast": 30, "slow": 21}})
    sup.update_strategy("trend", {"enabled": False})
    sup.state.params["breakout"] = {"entry": 100, "exit": 20}
    sup.update_strategy("breakout", {"params": {"entry": 30}})
    assert "breakout" not in sup.state.params  # user edit clears tuned values
    sup.remove_strategy("learned")
    ids = [s["id"] for s in sup.strategies_info()["strategies"]]
    assert ids == ["mean_reversion", "trend", "breakout", "macd_fast"]
    summary = sup.run_check("with custom set") if sup.start_trading("watch") is None else None
    assert "macd_fast" in summary["strategies"] and "trend" not in summary["strategies"]

    sup.stop_trading()
    out = sup.revert(strategies=True, learning=True)
    assert [s.id for s in sup.state.strategy_specs()] == ["mean_reversion", "index_core"]  # factory = accurate mode
    sup.restore_snapshot(out["snapshot"])
    assert "macd_fast" in [s.id for s in sup.state.strategy_specs()]
    # Survives a reload from disk.
    reloaded = LocalStore(sup.settings.state_path).load()
    assert "macd_fast" in [s.id for s in reloaded.strategy_specs()]


def test_revert_refused_while_running(world):
    sup, _, _ = world
    sup.start_trading("watch")
    with pytest.raises(ValueError):
        sup.revert()


def test_second_learn_click_is_refused_and_not_logged(world):
    sup, _, _ = world
    sup.jobs["learn"] = {"status": "running"}
    with pytest.raises(ValueError, match="already running"):
        sup.learn_now()
    assert not any("Learning started" in e["message"] for e in sup.events)


def test_learn_job_updates_state(world):
    sup, _, _ = world
    sup._learn_job()
    assert sup.state.last_tune


def codes(sup):
    return {i["code"]: i["level"] for i in sup.health()["issues"]}


def test_watchdog_reports_problems(world):
    sup, broker, clock = world
    sup._refresh_clock()
    sup._refresh_quotes(10)
    sup._refresh_account(15)
    assert sup.health()["level"] == "ok"
    sup.start_trading("watch")
    assert codes(sup)["watch_only"] == "info"
    sup.set_halt(True)
    sup.failures = 2
    c = codes(sup)
    assert c["halted"] == "warning" and c["check_failed"] == "critical"
    assert sup.health()["level"] == "critical"


def test_watchdog_notices_stalled_checks_and_stuck_orders(world):
    sup, broker, clock = world
    sup.controls = sup.controls.updated({"schedule": "intraday"})
    sup.start_trading("paper")
    sup._refresh_clock()
    sup._refresh_quotes(10)
    sup.run_check("first")
    clock.t = clock.t + timedelta(minutes=50)  # no check for 50 minutes while open
    sup._refresh_clock()
    sup._refresh_quotes(10)
    sup._refresh_account(15)
    c = codes(sup)
    assert c["checks_stalled"] == "critical"
    assert c["unfilled"] == "warning"  # the first check's orders are still open


def test_watchdog_logs_new_and_resolved_issues(world):
    sup, _, _ = world
    sup._refresh_clock()
    sup._refresh_quotes(10)
    sup._refresh_account(15)
    sup.failures = 1
    sup._watchdog()
    sup.failures = 0
    sup._watchdog()
    msgs = [e["message"] for e in sup.events if e["kind"] == "watchdog"]
    assert any("check(s) in a row failed" in m for m in msgs)
    assert any("resolved" in m for m in msgs)


def test_checks_record_predictions(world):
    sup, _, _ = world
    sup.start_trading("watch")
    sup.run_check("test")
    day = sup.ny_now().date().isoformat()
    snap = sup.predictions.days[day]
    assert snap["mode"] == "watch" and set(snap["symbols"]) == set(SYMBOLS)
    assert all(v["price"] > 0 for v in snap["symbols"].values())


def test_daily_stats_combine_equity_and_bot_orders(world):
    sup, broker, _ = world
    sup.start_trading("paper")
    sup.run_check("test")
    broker._orders[0]["status"] = "filled"
    broker._orders[0]["filled_qty"] = broker._orders[0]["qty"]
    broker._orders[0]["filled_avg_price"] = 100.0
    days = sup.daily_stats(30)["days"]
    assert [d["date"] for d in days] == ["2026-10-06", "2026-10-05"]
    today = days[0]
    assert today["profit_loss"] == 250.0
    assert today["orders"] == len(broker.placed) and today["filled"] == 1
    assert today["bought"] + today["sold"] == broker._orders[0]["qty"] * 100.0



def test_watchdog_flags_a_missing_close_check(world):
    sup, broker, clock = world
    sup.start_trading("watch")
    sup.next_check = datetime(2026, 10, 6, 16, 30, tzinfo=NY)  # pretend the scheduler is stuck
    at(clock, sup, 15, 52)
    sup._refresh_quotes(5)
    assert codes(sup).get("close_check_missing") == "critical"
