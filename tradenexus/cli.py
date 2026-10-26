"""Command line entry point.

    python -m tradenexus trade      # one trading session (run near the close)
    python -m tradenexus learn      # nightly: retune strategies, then AI review
    python -m tradenexus backtest   # replay history through the whole pipeline
    python -m tradenexus status     # what the bot currently believes
    python -m tradenexus resume     # restart after a drawdown halt
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import date, datetime, timezone

import pandas as pd

from .config import Settings, apply_risk_controls, load_dotenv
from .data import closes, load_alpaca_bars, synthetic_bars
from .engine import Decision, decide
from .state import BotState, now_iso, open_store

HISTORY_YEARS = 4.0
STALE_DAYS = 4


def _load_bars(settings: Settings, years: float = HISTORY_YEARS):
    return load_alpaca_bars(settings.alpaca_key, settings.alpaca_secret, settings.universe, years)


def _check_fresh(bars) -> None:
    last = closes(bars).index[-1]
    age = (pd.Timestamp(date.today()) - last).days
    if age > STALE_DAYS:
        raise RuntimeError(f"Market data is stale (last bar {last.date()}); refusing to trade.")


def _report(decision: Decision, state: BotState, equity: float, orders=None) -> dict:
    hist = decision.strategy_returns.tail(63)
    return {
        "as_of": str(decision.as_of.date()),
        "equity": round(equity, 2),
        "peak_equity": round(max(state.peak_equity, equity), 2),
        "drawdown": round(equity / max(state.peak_equity, equity) - 1, 4),
        "risk_multiplier_now": round(decision.throttle.multiplier, 3),
        "risk_reasons": decision.throttle.reasons,
        "strategies": {
            name: {
                "weight": round(decision.ensemble.weights.get(name, 0.0), 3),
                "sharpe_63d": round(decision.ensemble.scores.get(name, 0.0), 2),
                "return_21d": round(float((1 + hist[name].tail(21)).prod() - 1), 4),
                "return_63d": round(float((1 + hist[name]).prod() - 1), 4),
                "benched": name in decision.ensemble.benched,
                "params": state.params.get(name, "defaults"),
                "symbols_held": int((decision.signals_today[name] > 0).sum()),
            }
            for name in decision.strategy_returns.columns
        },
        "target_weights": {k: round(v, 4) for k, v in decision.targets.sort_values(ascending=False).items()},
        "gross_exposure": round(float(decision.targets.sum()), 3),
        "orders": [asdict(o) for o in orders] if orders is not None else None,
        "ai_paused": state.ai_paused,
        "recent_tuning": state.tune_history[-5:],
    }


def _market_backdrop(bars) -> dict:
    close = closes(bars)
    out = {}
    for sym in ("SPY", "QQQ", "TLT", "GLD"):
        if sym in close:
            c = close[sym].dropna()
            out[sym] = {
                "above_200d_avg": bool(c.iloc[-1] > c.tail(200).mean()),
                "return_21d": round(float(c.iloc[-1] / c.iloc[-22] - 1), 4),
                "vol_20d_annualised": round(float(c.pct_change().tail(20).std() * 252**0.5), 4),
            }
    return out


def cmd_trade(args, settings: Settings) -> int:
    from .broker import AlpacaBroker, plan_orders

    if not settings.paper:
        print("LIVE TRADING is unlocked. Real money is at risk.", file=sys.stderr)
    store = open_store(settings)
    state = store.load()
    apply_risk_controls(settings.risk, state.controls)
    broker = AlpacaBroker(settings.alpaca_key, settings.alpaca_secret, paper=settings.paper)
    if not broker.market_open() and not args.force:
        print("Market is closed; nothing to do. Use --force to run anyway.")
        return 0
    cancelled = broker.cancel_open_orders()
    account = broker.account()
    bars = _load_bars(settings)
    _check_fresh(bars)

    decision = decide(bars, state, settings, account.equity)
    prices = closes(bars).iloc[-1]
    orders = plan_orders(decision.targets, account, prices, settings.risk.min_trade)

    print(f"Equity ${account.equity:,.2f} | exposure x{decision.throttle.multiplier:.2f} "
          f"{'; '.join(decision.throttle.reasons)}")
    print("Strategy weights:", {k: round(v, 2) for k, v in decision.ensemble.weights.items()})
    submitted = []
    for o in orders:
        if args.dry_run:
            print(f"  [dry run] {o.side} {o.qty} {o.symbol} ({o.reason})")
            continue
        try:
            oid = broker.submit(o)
            submitted.append({**asdict(o), "id": oid})
            print(f"  {o.side} {o.qty} {o.symbol} ({o.reason})")
        except Exception as exc:  # one bad order shouldn't stop the rest
            print(f"  FAILED {o.side} {o.qty} {o.symbol}: {exc}", file=sys.stderr)
            store.journal("order_failed", {**asdict(o), "error": str(exc)})

    if not args.dry_run:
        state.peak_equity = max(state.peak_equity, account.equity)
        state.last_equity = account.equity
        state.last_run = now_iso()
        store.save(state)
        store.journal("trade", {**_report(decision, state, account.equity, orders),
                                "submitted": submitted, "cancelled_stale_orders": cancelled})
    return 0


def cmd_watch(args, settings: Settings) -> int:
    """Watch only: decide as if trading near the close, record the predictions,
    and score earlier ones. It reads the account but never sends or cancels an
    order, so it is safe to schedule next to anything."""
    from .accuracy import PredictionLog
    from .broker import AlpacaBroker, plan_orders
    from .live import AlpacaFeed, merge_live_bars
    from .strategies import load_plugins

    load_plugins("custom_strategies")
    store = open_store(settings)
    state = store.load()
    apply_risk_controls(settings.risk, state.controls)
    # On a fresh cloud machine the prediction log lives in the store, not on disk.
    shared = hasattr(store, "load_doc")
    log = PredictionLog(args.predictions)
    if shared:
        log.days = store.load_doc("predictions") or {}
    if args.once and pd.Timestamp.now(tz="America/New_York").date().isoformat() in log.days:
        print("Today's predictions are already recorded; nothing to do.")
        return 0
    broker = AlpacaBroker(settings.alpaca_key, settings.alpaca_secret, paper=True)
    is_open = broker.market_open()
    if not is_open and not args.force:
        print("Market is closed; nothing to watch. Use --force to run anyway.")
        return 0
    account = broker.account()
    bars = _load_bars(settings)
    _check_fresh(bars)
    stale: set[str] = set()
    if is_open:
        # Today's bar from live prices, the same way the live service builds it.
        today = pd.Timestamp.now(tz="America/New_York").date()
        quotes = AlpacaFeed(settings.alpaca_key, settings.alpaca_secret,
                            os.environ.get("TRADENEXUS_FEED", "iex")).snapshots(settings.universe)
        bars, stale = merge_live_bars(bars, quotes, today)
    close = closes(bars)
    day = close.index[-1].date().isoformat()

    decision = decide(bars, state, settings, account.equity)
    prices = close.iloc[-1]
    orders = plan_orders(decision.targets, account, prices, settings.risk.min_trade)

    log.record(day, now_iso(), "watch", {
        s: {"price": float(prices[s]), "conviction": round(float(decision.conviction.get(s, 0.0)), 4),
            "weight": round(float(decision.targets.get(s, 0.0)), 4)}
        for s in settings.universe if s in prices.index and s not in stale and prices[s] > 0
    })
    if shared:
        store.save_doc("predictions", log.days)
    scored = log.evaluate(close)

    picks = [s for s, c in decision.conviction.sort_values(ascending=False).items() if c > 0]
    print(f"Watch only, {day} | exposure x{decision.throttle.multiplier:.2f} "
          f"{'; '.join(decision.throttle.reasons)}")
    print("Picks:", ", ".join(picks) or "none")
    for o in orders:
        print(f"  [would place] {o.side} {o.qty} {o.symbol} ({o.reason})")
    for h in (1, 5):
        s = scored.get(f"h{h}") or {}
        if s.get("predictions"):
            print(f"Live picks, next {'day' if h == 1 else 'week'}: right {s['hit_rate'] * 100:.1f}% vs "
                  f"{s['base_rate'] * 100:.1f}% base over {s['days']} day(s), {s['predictions']} picks")
    report = {**_report(decision, state, account.equity, orders), "mode": "watch", "day": day,
              "picks": picks, "stale": sorted(stale), "live_score": {k: v for k, v in scored.items() if k != "daily"}}
    store.journal("watch", report)
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({**report, "daily": scored.get("daily", [])}, f, default=str)
    return 0


def cmd_learn(args, settings: Settings) -> int:
    from .tuner import tune

    store = open_store(settings)
    state = store.load()
    apply_risk_controls(settings.risk, state.controls)
    bars = _load_bars(settings)

    # 1. Retune strategy parameters on recent history.
    for r in tune(bars, state.params, settings.learning, state.strategy_specs()):
        if r.changed:
            state.params[r.strategy] = r.best
            entry = {"date": date.today().isoformat(), "strategy": r.strategy, "params": r.best,
                     "score": round(r.best_score, 3), "previous_score": round(r.current_score, 3)}
            state.tune_history = (state.tune_history + [entry])[-50:]
            print(f"Retuned {r.strategy}: {r.best} (score {r.current_score:.2f} -> {r.best_score:.2f})")
    state.last_tune = now_iso()

    # 2. AI review of the day.
    equity = state.last_equity or 100_000.0
    if settings.alpaca_key:
        from .broker import AlpacaBroker

        equity = AlpacaBroker(settings.alpaca_key, settings.alpaca_secret, settings.paper).account().equity
    decision = decide(bars, state, settings, equity)
    report = {**_report(decision, state, equity), "market": _market_backdrop(bars)}
    if settings.ai_review_enabled and not args.no_ai:
        try:
            from .ai_review import apply_review, make_client, run_review

            review = run_review(make_client(), settings.anthropic_model, report)
            if review is None:
                print("AI review was declined; keeping previous settings.")
            else:
                changes = apply_review(state, review, date.today())
                print("AI review:", review.summary)
                for c in changes:
                    print("  -", c)
                store.journal("ai_review", {"review": review.model_dump(), "changes": changes})
        except Exception as exc:
            # The review is advisory; the bot keeps working without it.
            print(f"AI review skipped: {exc}", file=sys.stderr)
    store.save(state)
    store.journal("learn", report)
    return 0


def cmd_backtest(args, settings: Settings) -> int:
    from .backtest import run_backtest

    if args.synthetic or not settings.alpaca_key:
        if not args.synthetic:
            print("No Alpaca keys set; using synthetic data.")
        bars = synthetic_bars(settings.universe, days=args.days)
    else:
        bars = _load_bars(settings, years=args.years)
    state = open_store(settings).load()
    apply_risk_controls(settings.risk, state.controls)
    result = run_backtest(bars, settings, retune_every=args.retune_every or None, specs=state.strategy_specs())
    metrics = result.metrics()
    print(json.dumps({k: round(v, 4) for k, v in metrics.items()}, indent=2))
    if result.tune_log:
        print(f"{len(result.tune_log)} parameter changes during the test:")
        for entry in result.tune_log:
            print("  ", entry)
    print("Average strategy weights:", result.ensemble.mean().round(2).to_dict())
    if args.out:
        pd.DataFrame({"bot": result.equity, "benchmark": result.benchmark}).to_csv(args.out)
    return 0


def cmd_resume(args, settings: Settings) -> int:
    """After a drawdown halt, restart from the current equity as the new peak."""
    store = open_store(settings)
    state = store.load()
    if state.last_equity is None:
        print("No trading history yet; nothing to reset.")
        return 0
    print(f"Peak equity reset from ${state.peak_equity:,.2f} to ${state.last_equity:,.2f}.")
    state.peak_equity = state.last_equity
    store.save(state)
    store.journal("resume", {"peak_equity": state.peak_equity})
    return 0


def cmd_accuracy(args, settings: Settings) -> int:
    """Holdout test: tune on the past, freeze, and score on unseen months."""
    import os

    from .accuracy import format_report, format_walk_forward, holdout_test, walk_forward_test
    from .strategies import load_plugins

    load_plugins("custom_strategies")
    state = open_store(settings).load()
    specs = state.strategy_specs()
    apply_risk_controls(settings.risk, state.controls)
    holdout = int(args.holdout_months * 21)
    if args.synthetic or not settings.alpaca_key:
        bars = synthetic_bars(settings.universe, days=args.days)
    else:
        bars = _load_bars(settings, years=args.years)
    if args.folds > 1:
        report = walk_forward_test(bars, settings, specs, folds=args.folds, test_days=holdout)
        print(format_walk_forward(report))
    else:
        report = holdout_test(bars, settings, specs, holdout_days=holdout)
        print(format_report(report))
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f)
    return 0


def cmd_experiment(args, settings: Settings) -> int:
    """Compare accuracy improvements on the same unseen years."""
    from .experiments import compare, format_table
    from .strategies import load_plugins

    load_plugins("custom_strategies")
    from dataclasses import replace

    specs = open_store(settings).load().strategy_specs()

    def load(universe):
        if args.synthetic or not settings.alpaca_key:
            return synthetic_bars(universe, days=args.days)
        bars = _load_bars(replace(settings, universe=universe), years=args.years)
        missing = sorted(set(universe) - set(bars))
        if missing:
            print(f"  (no data for {', '.join(missing)})")
        return bars

    rows = compare(load, settings, specs, folds=args.folds, only=args.only or None)
    print(format_table(rows))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1)
    return 0


def cmd_oversee(args, settings: Settings) -> int:
    from .oversee import run

    return run(url=args.url, watch=args.watch, interval=args.interval)


def cmd_serve(args, settings: Settings) -> int:
    """Run the live service: real-time prices, supervised trading, dashboard."""
    import os

    from .live import AlpacaFeed
    from .service import serve
    from .strategies import load_plugins
    from .supervisor import Supervisor

    problems = load_plugins(args.plugins)
    for p in problems:
        print("Plugin problem:", p, file=sys.stderr)
    broker = feed = None
    feed_name = os.environ.get("TRADENEXUS_FEED", "iex")
    if settings.alpaca_key:
        from .broker import AlpacaBroker

        broker = AlpacaBroker(settings.alpaca_key, settings.alpaca_secret, paper=settings.paper)
        feed = AlpacaFeed(settings.alpaca_key, settings.alpaca_secret, feed=feed_name)
    if not settings.paper:
        print("LIVE TRADING is unlocked in the environment. Real money is at risk.", file=sys.stderr)
    sup = Supervisor(settings, open_store(settings), broker=broker, feed=feed, feed_name=feed_name,
                     data_dir=os.path.dirname(settings.state_path) or ".", echo=True)
    sup.plugin_problems = problems
    serve(sup, port=args.port, open_browser=not args.no_browser, host=args.host)
    return 0


def cmd_status(args, settings: Settings) -> int:
    print(json.dumps(asdict(open_store(settings).load()), indent=2, default=str))
    return 0


DOTENV_COMMANDS = ("serve", "accuracy", "experiment", "oversee")


def main(argv=None) -> int:
    first = (argv if argv is not None else sys.argv[1:])[:1]
    if first and first[0] in DOTENV_COMMANDS:
        load_dotenv(".env")  # before the parser, so PORT / TRADENEXUS_HOST defaults see it
    parser = argparse.ArgumentParser(prog="tradenexus")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("trade", help="run one trading session")
    p.add_argument("--dry-run", action="store_true", help="plan orders but don't send them")
    p.add_argument("--force", action="store_true", help="run even if the market is closed")
    p.set_defaults(func=cmd_trade)

    p = sub.add_parser("watch", help="watch only: decide near the close, record and score predictions, no orders")
    p.add_argument("--force", action="store_true", help="run even if the market is closed")
    p.add_argument("--predictions", default=os.environ.get("TRADENEXUS_PREDICTIONS_PATH", ".tradenexus/predictions.json"),
                   help="file the predictions are kept in")
    p.add_argument("--out", help="also write the report as JSON")
    p.add_argument("--once", action="store_true", help="skip if today's predictions are already recorded")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("learn", help="retune strategies and run the AI review")
    p.add_argument("--no-ai", action="store_true")
    p.set_defaults(func=cmd_learn)

    p = sub.add_parser("backtest", help="replay history through the pipeline")
    p.add_argument("--synthetic", action="store_true", help="use generated data instead of Alpaca")
    p.add_argument("--years", type=float, default=6.0)
    p.add_argument("--days", type=int, default=1500, help="days of synthetic data")
    p.add_argument("--retune-every", type=int, default=126, help="days between retunes (0 = never)")
    p.add_argument("--out", help="write the equity curve to this CSV")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser("resume", help="after a drawdown halt, treat current equity as the new peak")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("status", help="print the saved state")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("accuracy", help="holdout test: train on the past, score on months the bot never saw")
    p.add_argument("--holdout-months", type=float, default=12, help="length of each unseen test period")
    p.add_argument("--folds", type=int, default=3, help="number of unseen test periods (1 = single holdout)")
    p.add_argument("--years", type=float, default=8.0)
    p.add_argument("--synthetic", action="store_true")
    p.add_argument("--days", type=int, default=1800, help="days of synthetic data")
    p.add_argument("--out", help="also write the full report as JSON")
    p.set_defaults(func=cmd_accuracy)

    p = sub.add_parser("experiment", help="compare accuracy improvements on the same unseen years")
    p.add_argument("--years", type=float, default=8.0)
    p.add_argument("--folds", type=int, default=3, help="number of unseen test years")
    p.add_argument("--only", nargs="*", help="only these variant names")
    p.add_argument("--synthetic", action="store_true")
    p.add_argument("--days", type=int, default=2200, help="days of synthetic data")
    p.add_argument("--out", help="also write the results as JSON")
    p.set_defaults(func=cmd_experiment)

    p = sub.add_parser("serve", help="run the live service and dashboard (real-time prices, supervised trading)")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    p.add_argument("--host", default=os.environ.get("TRADENEXUS_HOST", "127.0.0.1"),
                   help="127.0.0.1 (this PC only) or 0.0.0.0 for the cloud (needs TRADENEXUS_PASSWORD)")
    p.add_argument("--no-browser", action="store_true", help="don't open the dashboard automatically")
    p.add_argument("--plugins", default="custom_strategies", help="folder of custom strategy files")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("oversee", help="health report from a running service (add --watch to follow it)")
    p.add_argument("--url", help="service URL (default: the local service on this PC)")
    p.add_argument("--watch", action="store_true", help="keep following events and health changes")
    p.add_argument("--interval", type=float, default=15, help="seconds between polls with --watch")
    p.set_defaults(func=cmd_oversee)

    args = parser.parse_args(argv)
    return args.func(args, Settings.from_env())


if __name__ == "__main__":
    sys.exit(main())
