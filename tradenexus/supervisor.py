"""The live service's supervisor.

It watches the market clock and real-time prices, runs the decision pipeline
on a schedule while the market is open, places orders (or in watch mode only
logs what it would place), learns after the close, and keeps a running record
of everything so a person can supervise it from the dashboard.

Safety rules it follows:
- It only trades symbols in the configured universe and only cancels its own
  orders (client order ids start with ``BOT_PREFIX``).
- Trading always starts stopped after a restart unless the user opted in.
- Three failed checks in a row stop trading.
- Live (real money) trading still needs the unlock phrase in the environment;
  nothing here can switch it on.
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import traceback
from collections import deque
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .backtest import backtest_report, run_backtest
from .broker import BOT_PREFIX
from .config import LiveControls, Settings
from .data import synthetic_bars
from .engine import decide
from .live import merge_live_bars, plan_live_orders
from .state import BotState, now_iso
from .strategies import (
    CATALOG, MAX_STRATEGIES, StrategySpec, catalog_info, coerce_params, free_slot, new_id, param_kinds,
)
from .tuner import tune

NY = ZoneInfo("America/New_York")
OPEN_STATUSES = {"new", "accepted", "pending_new", "partially_filled", "held", "accepted_for_bidding",
                 "pending_replace", "calculated"}
HISTORY_YEARS = 4.0
MAX_FAILURES = 3


def iso(v):
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat(timespec="seconds")
    return v


class Supervisor:
    def __init__(self, settings: Settings, store, *, broker=None, feed=None, load_history=None,
                 now=None, data_dir: str = ".tradenexus", feed_name: str = "iex", echo: bool = False):
        self.echo = echo  # also print events to the console
        self.settings = settings
        self.store = store
        self.broker = broker
        self.feed = feed
        self.feed_name = feed_name
        self._load_history = load_history
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.data_dir = data_dir
        self.state: BotState = store.load()
        self.controls = LiveControls.from_dict(self.state.controls)

        self._lock = threading.RLock()  # guards everything below
        self._work = threading.Lock()  # one check or learning update at a time
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._eid = itertools.count(1)
        self.events: deque = deque(maxlen=500)

        self.running = False
        self.started_at = iso(self._now())
        self.clock: dict | None = None
        self.account: dict | None = None
        self.positions: list[dict] = []
        self.orders_today: list[dict] = []
        self.quotes: dict = {}
        self.history = None
        self.history_day: str | None = None
        self.last_decision: dict | None = None
        self.next_check: datetime | None = None
        self.last_check: datetime | None = None
        self.checked_day: str | None = None
        self.failures = 0
        self.jobs: dict[str, dict] = {}
        self.backtest: dict | None = self._read_json(os.path.join(data_dir, "backtest.json"))
        self.plugin_problems: list[str] = []
        self._order_status: dict[str, str] = {}
        self._due = {"clock": datetime.min.replace(tzinfo=timezone.utc), "quotes": datetime.min.replace(tzinfo=timezone.utc),
                     "account": datetime.min.replace(tzinfo=timezone.utc)}
        self._errors_logged: dict[str, datetime] = {}

    # ------------------------------------------------------------------ basics

    def log(self, level: str, message: str, kind: str = "note", **data) -> dict:
        ev = {"id": next(self._eid), "at": iso(self._now()), "level": level, "kind": kind, "message": message}
        if data:
            ev["data"] = data
        with self._lock:
            self.events.append(ev)
        if self.echo:
            line = f"{self._now().astimezone().strftime('%H:%M:%S')}  {level.upper():5}  {message}"
            try:
                print(line, flush=True)
            except UnicodeEncodeError:  # a console that can't show dashes or arrows
                print(line.encode("ascii", "replace").decode(), flush=True)
            except OSError:
                pass
        return ev

    def _log_error_once(self, key: str, message: str, every=timedelta(minutes=5)) -> None:
        now = self._now()
        last = self._errors_logged.get(key)
        if last is None or now - last >= every:
            self._errors_logged[key] = now
            self.log("error", message, "error")

    def _save(self) -> None:
        with self._lock:
            self.state.controls = self.controls.to_dict()
            self.store.save(self.state)

    def _journal(self, kind: str, payload: dict) -> None:
        try:
            self.store.journal(kind, payload)
        except Exception as exc:  # the journal must never stop trading
            self._log_error_once("journal", f"Couldn't write the journal: {exc}")

    @staticmethod
    def _read_json(path: str):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def ny_now(self) -> datetime:
        return self._now().astimezone(NY)

    @property
    def has_keys(self) -> bool:
        return self.broker is not None

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        mode = "PAPER" if self.settings.paper else "LIVE (real money)"
        self.log("info", f"Service started. Account: {mode}. Trading is stopped.", "service")
        if not self.has_keys:
            self.log("warn", "No Alpaca keys found in .env, so prices and trading are unavailable.", "service")
        if self.controls.resume_on_restart and self.has_keys:
            self.start_trading(self.controls.mode, reason="resume on restart is on")
        self._thread = threading.Thread(target=self._run, name="supervisor", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                self._log_error_once("tick", f"Supervisor error: {exc}")
                traceback.print_exc()
            self._stop.wait(1.0)

    # ------------------------------------------------------------------ the tick

    def tick(self) -> None:
        """One pass of the loop: refresh what's due, then trade or learn."""
        if not self.has_keys:
            return
        now = self._now()
        if now >= self._due["clock"]:
            self._refresh_clock()
        is_open = bool(self.clock and self.clock["is_open"])
        today = self.ny_now().date().isoformat()
        if self.history_day != today and not self._job_running("history"):
            self._start_job("history", self._load_history_job)
        if self.feed and now >= self._due["quotes"]:
            self._refresh_quotes(10 if is_open else 60)
        if now >= self._due["account"]:
            self._refresh_account(15 if (is_open or self.running) else 120)
        if self.running:
            self._maybe_check(now, is_open)
        if (self.controls.auto_learn and not is_open and self._learn_due()
                and not self._job_running("learn") and self.history is not None):
            self.learn_now(auto=True)

    def _refresh_clock(self) -> None:
        try:
            clock = self.broker.clock()
            with self._lock:
                was_open = self.clock and self.clock["is_open"]
                self.clock = clock
            if was_open is not None and was_open != clock["is_open"]:
                self.log("info", "Market opened." if clock["is_open"] else "Market closed.", "market")
                if not clock["is_open"]:
                    with self._lock:
                        self.next_check = None
            self._due["clock"] = self._now() + timedelta(seconds=30)
        except Exception as exc:
            self._log_error_once("clock", f"Couldn't read the market clock: {exc}")
            self._due["clock"] = self._now() + timedelta(seconds=30)

    def _refresh_quotes(self, every: int) -> None:
        try:
            quotes = self.feed.snapshots(self.settings.universe)
            with self._lock:
                self.quotes = quotes
                self.quotes_at = iso(self._now())
        except Exception as exc:
            self._log_error_once("quotes", f"Couldn't fetch live prices: {exc}")
        self._due["quotes"] = self._now() + timedelta(seconds=every)

    def _session_start(self) -> datetime:
        ny = self.ny_now()
        return ny.replace(hour=9, minute=30, second=0, microsecond=0)

    def _refresh_account(self, every: int) -> None:
        try:
            account = self.broker.account_info()
            positions = self.broker.positions()
            orders = self.broker.orders(after=self._session_start().replace(hour=0, minute=0))
            with self._lock:
                self.account, self.positions, self.orders_today = account, positions, orders
            self._track_fills(orders)
        except Exception as exc:
            self._log_error_once("account", f"Couldn't read the account: {exc}")
        self._due["account"] = self._now() + timedelta(seconds=every)

    def _track_fills(self, orders: list[dict]) -> None:
        for o in orders:
            if not (o.get("client_order_id") or "").startswith(BOT_PREFIX):
                continue
            old, new = self._order_status.get(o["id"]), o["status"]
            self._order_status[o["id"]] = new
            if old is None or old == new:
                continue
            qty = f"{o['filled_qty']:g}" if o.get("filled_qty") else f"{o['qty']:g}"
            if new == "filled":
                self.log("trade", f"Filled: {o['side']} {qty} {o['symbol']} at ${o['filled_avg_price']:,.2f}", "fill", order=o)
            elif new == "partially_filled":
                self.log("info", f"Partly filled: {o['side']} {qty} of {o['qty']:g} {o['symbol']}", "fill", order=o)
            elif new in ("rejected", "expired"):
                self.log("warn", f"Order {new}: {o['side']} {o['qty']:g} {o['symbol']}", "order", order=o)

    # ------------------------------------------------------------------ schedule

    def _window(self) -> tuple[datetime, datetime] | None:
        """(earliest first check, last moment to send orders) for today's session."""
        if not self.clock or not self.clock["is_open"]:
            return None
        close = pd.Timestamp(self.clock["next_close"]).to_pydatetime().astimezone(NY)
        start = self._session_start()
        last = close - timedelta(minutes=self.controls.stop_before_close_minutes)
        if self.controls.schedule == "near_close":
            start = close - timedelta(minutes=self.controls.close_check_minutes)
        else:
            start = start + timedelta(minutes=self.controls.open_delay_minutes)
        return start, last

    def _maybe_check(self, now: datetime, is_open: bool) -> None:
        if not is_open:
            return
        window = self._window()
        if window is None:
            return
        start, last = window
        today = self.ny_now().date().isoformat()
        if self.controls.schedule == "near_close" and self.checked_day == today:
            with self._lock:
                self.next_check = None
            return
        with self._lock:
            if self.next_check is None or self.next_check.astimezone(NY).date().isoformat() != today:
                self.next_check = max(start, now.astimezone(NY))
            due = self.next_check
        if now < due or now > last:
            return
        self.run_check("scheduled")
        interval = timedelta(minutes=self.controls.interval_minutes)
        with self._lock:
            nxt = due + interval
            while nxt <= self._now():
                nxt += interval
            self.next_check = nxt if self.controls.schedule == "intraday" and nxt <= last else None
            self.checked_day = today

    # ------------------------------------------------------------------ trading

    def start_trading(self, mode: str, reason: str = "") -> None:
        if mode not in LiveControls.CHOICES["mode"]:
            raise ValueError("mode must be watch or paper")
        if not self.has_keys:
            raise ValueError("Add your Alpaca paper keys to .env and restart the service first.")
        with self._lock:
            self.controls = self.controls.updated({"mode": mode})
            self.running = True
            self.failures = 0
            self.next_check = None
        self._save()
        what = "Watching (no orders will be sent)" if mode == "watch" else (
            "Paper trading" if self.settings.paper else "LIVE TRADING WITH REAL MONEY")
        self.log("info", f"{what} started{' — ' + reason if reason else ''}. "
                 f"Budget ${self.controls.capital_usd:,.0f}, max ${self.controls.max_order_usd:,.0f} per order.", "control")
        self._journal("control", {"action": "start", "mode": mode, "controls": self.controls.to_dict()})

    def stop_trading(self, reason: str = "stopped from the dashboard") -> int:
        with self._lock:
            was = self.running
            self.running = False
            self.next_check = None
        cancelled = self._cancel_bot_orders() if was else 0
        if was:
            self.log("info", f"Trading stopped ({reason}). Cancelled {cancelled} pending order(s). Positions are kept.", "control")
            self._journal("control", {"action": "stop", "reason": reason, "cancelled": cancelled})
        return cancelled

    def _cancel_bot_orders(self) -> int:
        if not self.broker:
            return 0
        n = 0
        try:
            for o in self.broker.orders(open_only=True):
                if (o.get("client_order_id") or "").startswith(BOT_PREFIX):
                    self.broker.cancel(o["id"])
                    n += 1
        except Exception as exc:
            self.log("error", f"Couldn't cancel pending orders: {exc}", "error")
        return n

    def set_halt(self, on: bool) -> None:
        with self._lock:
            self.state.halted = bool(on)
        self._save()
        if on:
            self.log("warn", "Halt is ON: the bot will sell its positions and hold cash at the next check.", "control")
            if self.running and self.clock and self.clock["is_open"]:
                with self._lock:
                    self.next_check = self.ny_now()
        else:
            self.log("info", "Halt is off: normal targets resume at the next check.", "control")
        self._journal("control", {"action": "halt", "on": bool(on)})

    def check_now(self) -> None:
        if not self.running:
            raise ValueError("Start the bot first.")
        if not (self.clock and self.clock["is_open"]):
            raise ValueError("The market is closed.")
        with self._lock:
            self.next_check = self.ny_now()

    def close_all(self) -> dict:
        """Stop trading, cancel the bot's orders and close every position in the
        universe at market. Positions outside the universe are left alone."""
        if not self.broker:
            raise ValueError("No broker connection.")
        cancelled = self.stop_trading("close all requested")
        closed, failed = [], []
        universe = set(self.settings.universe)
        for p in self.broker.positions():
            if p["symbol"] not in universe or not p["qty"]:
                continue
            try:
                self.broker.close_position(p["symbol"])
                closed.append(p["symbol"])
            except Exception as exc:
                failed.append(f"{p['symbol']}: {exc}")
        self.log("warn", f"Close all: closing {len(closed)} position(s) at market"
                 + (f"; {len(failed)} failed" if failed else "") + ".", "control", closed=closed, failed=failed)
        self._journal("control", {"action": "close_all", "closed": closed, "failed": failed, "cancelled": cancelled})
        self._due["account"] = self._now()
        return {"closed": closed, "failed": failed, "cancelled": cancelled}

    def run_check(self, reason: str) -> dict | None:
        """One decision: live bars -> targets -> orders. Holds the work lock."""
        if self.history is None:
            self.log("warn", "Skipped a check: daily price history is still loading.", "check")
            return None
        with self._work:
            try:
                summary = self._check(reason)
                self.failures = 0
                return summary
            except Exception as exc:
                self.failures += 1
                self.log("error", f"Check failed ({self.failures}/{MAX_FAILURES}): {exc}", "error")
                traceback.print_exc()
                if self.failures >= MAX_FAILURES:
                    self.stop_trading(f"{MAX_FAILURES} checks failed in a row")
                return None

    def _check(self, reason: str) -> dict:
        now = self._now()
        today = self.ny_now().date()
        controls = self.controls
        account = self.broker.account_info()
        if account["trading_blocked"] or account["account_blocked"]:
            raise RuntimeError("Alpaca reports the account is blocked from trading.")
        if controls.mode == "paper":
            self._cancel_bot_orders()
        positions = self.broker.positions()
        orders = self.broker.orders(after=self._session_start().replace(hour=0, minute=0))
        quotes = self.feed.snapshots(self.settings.universe)
        with self._lock:
            self.quotes = quotes
            self.account, self.positions, self.orders_today = account, positions, orders
        bars, stale = merge_live_bars(self.history, quotes, today, now)
        equity = account["equity"]
        with self._lock:
            if account.get("last_equity"):
                self.state.last_equity = account["last_equity"]
            self.state.peak_equity = max(self.state.peak_equity, equity)
            decision = decide(bars, self.state, self.settings, equity)

        budget = max(0.0, min(controls.capital_usd, equity))
        prices = pd.Series({s: q.price for s, q in quotes.items()}, dtype=float)
        recent = {}
        for o in sorted(orders, key=lambda o: str(o.get("submitted_at"))):
            if (o.get("client_order_id") or "").startswith(BOT_PREFIX) and (o.get("filled_qty") or 0) > 0:
                recent[o["symbol"]] = (o["side"], pd.Timestamp(o["filled_at"] or o["submitted_at"]).to_pydatetime())
        held = {p["symbol"]: p["qty"] for p in positions}
        planned, skipped = plan_live_orders(
            decision.targets, held, prices, budget=budget, controls=controls, universe=self.settings.universe,
            cash=account["cash"], stale=stale, recent_trades=recent, now=now,
            force_exits=decision.throttle.multiplier == 0,
        )
        sent_today = sum((o.get("client_order_id") or "").startswith(BOT_PREFIX) for o in orders)
        room = max(0, controls.max_orders_per_day - sent_today)
        if len(planned) > room:
            self.log("warn", f"Daily order limit: sending {room} of {len(planned)} orders.", "check")
            planned = planned[:room]

        results = []
        stamp = now.astimezone(NY).strftime("%Y%m%d-%H%M%S")
        for o in planned:
            row = {**asdict(o), "price": float(prices.get(o.symbol, float("nan"))),
                   "value": round(o.qty * float(prices.get(o.symbol, 0.0)), 2)}
            price_txt = f"limit ${o.limit_price:,.2f}" if o.limit_price else "market"
            if controls.mode == "watch":
                row["status"] = "not sent (watch only)"
                self.log("info", f"Would {o.side} {o.qty} {o.symbol} ({price_txt}, ~${row['value']:,.0f}) — {o.reason}",
                         "order", order=row)
            else:
                cid = f"{BOT_PREFIX}{stamp}-{o.symbol}-{o.side}"
                try:
                    r = self.broker.place(o, cid)
                    row.update(status=r["status"], id=r["id"], client_order_id=cid)
                    self.log("trade", f"Sent {o.side} {o.qty} {o.symbol} ({price_txt}, ~${row['value']:,.0f}) — {o.reason}",
                             "order", order=row)
                except Exception as exc:
                    row["status"] = f"failed: {exc}"
                    self.log("error", f"Order failed: {o.side} {o.qty} {o.symbol}: {exc}", "error", order=row)
            results.append(row)

        specs = {s.id: s for s in self.state.strategy_specs()}
        summary = {
            "at": iso(now), "reason": reason, "mode": controls.mode, "equity": equity, "budget": budget,
            "throttle": {"multiplier": round(decision.throttle.multiplier, 3), "reasons": decision.throttle.reasons},
            "strategies": {
                name: {"weight": round(decision.ensemble.weights.get(name, 0.0), 4),
                       "sharpe_63d": round(decision.ensemble.scores.get(name, 0.0), 2),
                       "benched": name in decision.ensemble.benched,
                       "paused": name in self.state.active_pauses(today.isoformat()),
                       "symbols": int((decision.signals_today[name] > 0).sum()),
                       "title": specs[name].display if name in specs else name}
                for name in decision.strategy_returns.columns
            },
            "targets": {s: round(float(w), 4) for s, w in decision.targets.sort_values(ascending=False).items()},
            "orders": results,
            "skipped": [asdict(s) for s in skipped],
            "stale": sorted(stale),
        }
        with self._lock:
            self.last_decision = summary
            self.last_check = now
            self.state.last_run = now_iso()
        self._save()
        self._journal("live_check", summary)
        n_sent = len(results)
        verb = "would place" if controls.mode == "watch" else "placed"
        th = decision.throttle
        self.log("info", f"Check done: {verb} {n_sent} order(s); exposure x{th.multiplier:.2f}"
                 + (f" ({'; '.join(th.reasons)})" if th.reasons else "")
                 + (f"; {len(stale)} stale quote(s)" if stale else ""), "check")
        self._due["account"] = self._now() + timedelta(seconds=5)
        return summary

    # ------------------------------------------------------------------ background jobs

    def _job_running(self, name: str) -> bool:
        with self._lock:
            return self.jobs.get(name, {}).get("status") == "running"

    def _start_job(self, name: str, fn, *args) -> None:
        with self._lock:
            if self.jobs.get(name, {}).get("status") == "running":
                raise ValueError({"learn": "Learning is already running.", "backtest": "A backtest is already running."}
                                 .get(name, f"{name} is already running"))
            self.jobs[name] = {"status": "running", "started": iso(self._now()), "message": ""}

        def wrapper():
            try:
                msg = fn(*args) or "done"
                with self._lock:
                    self.jobs[name].update(status="done", finished=iso(self._now()), message=msg)
            except Exception as exc:
                traceback.print_exc()
                with self._lock:
                    self.jobs[name].update(status="failed", finished=iso(self._now()), message=str(exc))
                self.log("error", f"{name.capitalize()} failed: {exc}", "error")

        threading.Thread(target=wrapper, name=f"job-{name}", daemon=True).start()

    def _fetch_history(self, years: float):
        if self._load_history:
            return self._load_history(self.settings, years)
        from .cli import _load_bars

        return _load_bars(self.settings, years=years)

    def _load_history_job(self) -> str:
        today = self.ny_now().date().isoformat()
        bars = self._fetch_history(HISTORY_YEARS)
        if not bars:
            raise RuntimeError("no daily bars returned")
        with self._lock:
            self.history, self.history_day = bars, today
        last = max(b.index[-1] for b in bars.values()).date()
        msg = f"Loaded daily history for {len(bars)} symbols through {last}."
        self.log("info", msg, "data")
        return msg

    def _learn_due(self) -> bool:
        ny = self.ny_now()
        if ny.weekday() >= 5 or (ny.hour, ny.minute) < (16, 10):
            return False
        last = self.state.last_tune
        return last is None or datetime.fromisoformat(last).astimezone(NY).date() < ny.date()

    def learn_now(self, auto: bool = False) -> None:
        if self.history is None:
            raise ValueError("Daily price history is still loading; try again in a moment.")
        self._start_job("learn", self._learn_job)
        self.log("info", "Learning started: retuning every enabled strategy" + (" (nightly)." if auto else "."), "learn")

    def _learn_job(self) -> str:
        specs = self.state.strategy_specs()
        with self._lock:
            params = {k: dict(v) for k, v in self.state.params.items()}
        results = tune(self.history, params, self.settings.learning, specs)
        changed = [r for r in results if r.changed]
        names = {s.id: s.display for s in specs}
        with self._work, self._lock:
            for r in changed:
                self.state.params[r.strategy] = r.best
                entry = {"date": self.ny_now().date().isoformat(), "strategy": r.strategy, "params": r.best,
                         "score": round(r.best_score, 3), "previous_score": round(r.current_score, 3)}
                self.state.tune_history = (self.state.tune_history + [entry])[-50:]
                self.log("info", f"Retuned {names.get(r.strategy, r.strategy)}: {r.best} "
                         f"(score {r.current_score:.2f} → {r.best_score:.2f})", "learn")
            self.state.last_tune = now_iso()
        self._save()
        review_note = self._ai_review()
        self._journal("learn", {"changed": [r.strategy for r in changed], "results": [asdict(r) for r in results]})
        msg = f"Learning done: {len(changed)} of {len(results)} strategies retuned." + review_note
        self.log("info", msg, "learn")
        return msg

    def _ai_review(self) -> str:
        if not (self.settings.ai_review_enabled and os.environ.get("ANTHROPIC_API_KEY") and self.account):
            return ""
        try:
            from .ai_review import apply_review, make_client, run_review
            from .cli import _market_backdrop, _report

            with self._lock:
                decision = decide(self.history, self.state, self.settings, self.account["equity"])
                report = {**_report(decision, self.state, self.account["equity"]), "market": _market_backdrop(self.history)}
            review = run_review(make_client(), self.settings.anthropic_model, report)
            if review is None:
                return " AI review declined."
            with self._lock:
                changes = apply_review(self.state, review, self.ny_now().date())
            self._save()
            self.log("info", "AI review: " + review.summary + (" Changes: " + "; ".join(changes) if changes else ""), "learn")
            self._journal("ai_review", {"review": review.model_dump(), "changes": changes})
            return " AI review done."
        except Exception as exc:
            text = str(exc)
            if "anthropic-workspace-id" in text:
                text = "your Anthropic API key isn't scoped to a workspace. Add ANTHROPIC_WORKSPACE_ID to .env and restart."
            self.log("warn", f"AI review skipped: {text[:300]}", "learn")
            return " AI review skipped."

    def run_backtest(self, years: float = 6.0, retune_every: int = 126) -> None:
        if not (1 <= years <= 10):
            raise ValueError("years must be between 1 and 10")
        self._start_job("backtest", self._backtest_job, years, retune_every)
        self.log("info", f"Backtest started: {years:g} years with the current strategies.", "backtest")

    def _backtest_job(self, years: float, retune_every: int) -> str:
        specs = self.state.strategy_specs()
        bars = self._fetch_history(years)
        result = run_backtest(bars, self.settings, retune_every=retune_every or None, specs=specs)
        report = backtest_report(result, self.settings, specs, source="alpaca", years=years, retune_every=retune_every)
        os.makedirs(self.data_dir, exist_ok=True)
        with open(os.path.join(self.data_dir, "backtest.json"), "w", encoding="utf-8") as f:
            json.dump(report, f)
        with self._lock:
            self.backtest = report
        m = report["metrics"]
        msg = (f"Backtest done: bot {m['bot_total_return']:+.1%} (max drawdown {m['bot_max_drawdown']:.1%}) "
               f"vs SPY {m['benchmark_total_return']:+.1%}.")
        self.log("info", msg, "backtest")
        return msg

    # ------------------------------------------------------------------ settings

    def update_controls(self, changes: dict) -> dict:
        changes = {k: v for k, v in changes.items() if k != "mode"}  # mode is set by start
        with self._lock:
            self.controls = self.controls.updated(changes)
            if "schedule" in changes or "interval_minutes" in changes:
                self.next_check = None
        self._save()
        self.log("info", "Settings updated: " + ", ".join(f"{k} = {v}" for k, v in changes.items()), "control")
        self._journal("control", {"action": "settings", "changes": changes})
        return self.controls.to_dict()

    # ------------------------------------------------------------------ strategies

    def _specs(self) -> list[StrategySpec]:
        return self.state.strategy_specs()

    def _put_specs(self, specs: list[StrategySpec]) -> None:
        self.state.strategies = [s.to_dict() for s in specs]

    def strategies_info(self) -> dict:
        with self._lock:
            specs = self._specs()
            return {
                "strategies": [
                    {**s.to_dict(), "title": s.display, "type_title": s.cls.title or s.type,
                     "description": s.cls.description, "defaults": s.cls.defaults, "kinds": param_kinds(s.cls),
                     "effective": {**s.cls.defaults, **s.params, **self.state.params.get(s.id, {})},
                     "tuned": self.state.params.get(s.id, {}),
                     "paused_until": self.state.ai_paused.get(s.id)}
                    for s in specs
                ],
                "catalog": catalog_info(),
                "max": MAX_STRATEGIES,
                "plugin_problems": self.plugin_problems,
            }

    @staticmethod
    def _smoke_test(spec: StrategySpec) -> None:
        """Run a new or edited strategy on synthetic prices before accepting it."""
        bars = synthetic_bars(["TEST"], days=400, seed=11)["TEST"]
        from .strategies import make

        expo = make(spec).exposure(bars)
        if not isinstance(expo, pd.Series) or len(expo) != len(bars):
            raise ValueError("the strategy must return one exposure per day")
        if not expo.fillna(0).between(0, 1).all():
            raise ValueError("exposure values must be between 0 and 1")

    def add_strategy(self, data: dict) -> dict:
        stype = data.get("type")
        if stype not in CATALOG:
            raise ValueError("pick a strategy type from the catalog")
        with self._lock:
            specs = self._specs()
            if len(specs) >= MAX_STRATEGIES:
                raise ValueError(f"the bot supports up to {MAX_STRATEGIES} strategies; remove one first")
            cls = CATALOG[stype]
            label = str(data.get("label") or "").strip()[:40]
            spec = StrategySpec(id=new_id(specs, label or stype), type=stype, label=label,
                                params=coerce_params(cls, data.get("params") or {}),
                                enabled=bool(data.get("enabled", True)), slot=free_slot(specs))
        try:
            self._smoke_test(spec)
        except Exception as exc:
            raise ValueError(f"that strategy failed a test run: {exc}") from exc
        with self._lock:
            self._put_specs(self._specs() + [spec])
        self._save()
        self.log("info", f"Added strategy {spec.display} ({spec.type}).", "strategy")
        self._journal("strategy", {"action": "add", "spec": spec.to_dict()})
        return spec.to_dict()

    def update_strategy(self, sid: str, data: dict) -> dict:
        with self._lock:
            specs = self._specs()
            spec = next((s for s in specs if s.id == sid), None)
            if spec is None:
                raise KeyError(sid)
            changed = []
            if "label" in data:
                spec.label = str(data["label"] or "").strip()[:40]
                changed.append("name")
            if "params" in data:
                spec.params = coerce_params(spec.cls, data["params"] or {})
                self.state.params.pop(sid, None)  # user settings replace tuned ones
                changed.append("settings")
            if "enabled" in data:
                if not data["enabled"] and sum(s.enabled for s in specs if s.id != sid) == 0:
                    raise ValueError("at least one strategy must stay on")
                spec.enabled = bool(data["enabled"])
                changed.append("on" if spec.enabled else "off")
        if "params" in data:
            try:
                self._smoke_test(spec)
            except Exception as exc:
                raise ValueError(f"those settings failed a test run: {exc}") from exc
        with self._lock:
            self._put_specs(specs)
        self._save()
        self.log("info", f"Updated {spec.display}: {', '.join(changed)}.", "strategy")
        self._journal("strategy", {"action": "update", "spec": spec.to_dict()})
        return spec.to_dict()

    def remove_strategy(self, sid: str) -> None:
        with self._lock:
            specs = self._specs()
            spec = next((s for s in specs if s.id == sid), None)
            if spec is None:
                raise KeyError(sid)
            rest = [s for s in specs if s.id != sid]
            if not any(s.enabled for s in rest):
                raise ValueError("at least one strategy must stay on")
            self._put_specs(rest)
            self.state.params.pop(sid, None)
            self.state.ai_paused.pop(sid, None)
        self._save()
        self.log("info", f"Removed strategy {spec.display}.", "strategy")
        self._journal("strategy", {"action": "remove", "spec": spec.to_dict()})

    def reset_strategy(self, sid: str) -> None:
        with self._lock:
            specs = self._specs()
            spec = next((s for s in specs if s.id == sid), None)
            if spec is None:
                raise KeyError(sid)
            spec.params = {}
            self.state.params.pop(sid, None)
            self._put_specs(specs)
        self._save()
        self.log("info", f"{spec.display} is back on its default settings.", "strategy")

    # ------------------------------------------------------------------ revert & snapshots

    @property
    def snapshot_dir(self) -> str:
        return os.path.join(self.data_dir, "snapshots")

    def snapshot(self, label: str) -> str:
        os.makedirs(self.snapshot_dir, exist_ok=True)
        stamp = self.ny_now().strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}-{label}.json"
        with self._lock, open(os.path.join(self.snapshot_dir, name), "w", encoding="utf-8") as f:
            json.dump(asdict(self.state), f, indent=1, default=str)
        return name

    def list_snapshots(self) -> list[dict]:
        if not os.path.isdir(self.snapshot_dir):
            return []
        return [{"name": n, "at": n[:15]} for n in sorted(os.listdir(self.snapshot_dir), reverse=True) if n.endswith(".json")][:30]

    def revert(self, *, strategies: bool = True, learning: bool = True, controls: bool = False,
               peak: bool = False) -> dict:
        """Back to factory settings. Saves a snapshot first so it can be undone."""
        if self.running:
            raise ValueError("Stop the bot before reverting.")
        name = self.snapshot("before-revert")
        done = []
        with self._lock:
            if strategies:
                self.state.strategies = []
                self.state.params = {}
                done.append("strategies and tuned settings")
            if learning:
                self.state.ai_risk_multiplier = 1.0
                self.state.ai_paused = {}
                self.state.ai_review = {}
                self.state.halted = False
                done.append("AI risk changes and pauses")
            if controls:
                self.controls = LiveControls()
                done.append("trade settings")
            if peak and self.account:
                self.state.peak_equity = self.account["equity"]
                done.append("peak equity")
        self._save()
        msg = "Reverted " + (", ".join(done) or "nothing") + f". Snapshot saved as {name}."
        self.log("warn", msg, "control")
        self._journal("control", {"action": "revert", "reset": done, "snapshot": name})
        return {"snapshot": name, "reset": done}

    def restore_snapshot(self, name: str) -> None:
        if self.running:
            raise ValueError("Stop the bot before restoring.")
        if os.path.basename(name) != name or not name.endswith(".json"):
            raise ValueError("bad snapshot name")
        data = self._read_json(os.path.join(self.snapshot_dir, name))
        if data is None:
            raise KeyError(name)
        self.snapshot("before-restore")
        old = BotState.from_dict(data)
        with self._lock:
            for f in ("strategies", "params", "tune_history", "controls", "ai_risk_multiplier", "ai_paused",
                      "ai_review", "halted"):
                setattr(self.state, f, getattr(old, f))
            self.controls = LiveControls.from_dict(self.state.controls)
        self._save()
        self.log("warn", f"Restored settings from {name}.", "control")

    # ------------------------------------------------------------------ read models

    def status(self) -> dict:
        with self._lock:
            targets = (self.last_decision or {}).get("targets", {})
            budget = (self.last_decision or {}).get("budget")
            universe = set(self.settings.universe)
            positions = [{**p, "managed": p["symbol"] in universe, "target_weight": targets.get(p["symbol"], 0.0)}
                         for p in self.positions]
            invested = sum(p["market_value"] or 0 for p in positions if p["managed"])
            orders = sorted(self.orders_today, key=lambda o: str(o.get("submitted_at")), reverse=True)[:60]
            return {
                "service": {"started_at": self.started_at, "paper": self.settings.paper, "keys": self.has_keys,
                            "feed": self.feed_name, "universe": self.settings.universe,
                            "plugin_problems": self.plugin_problems},
                "trading": {"running": self.running, "mode": self.controls.mode, "halted": self.state.halted,
                            "next_check": iso(self.next_check), "last_check": iso(self.last_check),
                            "failures": self.failures, "schedule": self.controls.schedule},
                "market": {k: iso(v) for k, v in (self.clock or {}).items()},
                "account": self.account,
                "bot": {"invested": invested, "budget": budget or min(self.controls.capital_usd, (self.account or {}).get("equity") or 0),
                        "peak_equity": self.state.peak_equity},
                "positions": positions,
                "orders": [{**{k: iso(v) for k, v in o.items()},
                            "bot": (o.get("client_order_id") or "").startswith(BOT_PREFIX)} for o in orders],
                "quotes": {s: q.to_dict() for s, q in self.quotes.items()},
                "quotes_at": getattr(self, "quotes_at", None),
                "decision": self.last_decision,
                "controls": self.controls.to_dict(),
                "jobs": self.jobs,
                "learning": {"last_tune": self.state.last_tune, "ai_multiplier": self.state.ai_risk_multiplier,
                             "ai_paused": self.state.ai_paused,
                             "ai_summary": (self.state.ai_review or {}).get("summary"),
                             "tune_history": self.state.tune_history[-20:]},
                "history": {"loaded": self.history is not None, "day": self.history_day},
                "last_event": self.events[-1]["id"] if self.events else 0,
            }

    def events_after(self, after: int) -> list[dict]:
        with self._lock:
            return [e for e in self.events if e["id"] > after]

    def journal(self, limit: int = 100) -> list[dict]:
        try:
            return self.store.recent(limit)
        except Exception as exc:
            raise RuntimeError(f"couldn't read the journal: {exc}") from exc
