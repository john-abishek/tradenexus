"""How accurate is the bot on data it has never seen?

Two measurements:

1. Holdout test. Strategy settings are tuned only on history up to a cutoff,
   then frozen, and the whole pipeline runs over the months after the cutoff.
   Nothing from the test period reaches training, so this is the closest a
   backtest gets to "future data". Comparing it with the same settings on the
   training period shows how much of the backtest was overfitting.

2. Live tracker. Every live check (watch or paper) records what the bot
   predicted for each symbol at that moment. Once the next closes are known,
   those predictions are scored the same way. This is the real test.

Prediction accuracy is scored per symbol-day:
- hit rate: when the bot wanted to own a symbol, how often it went up over the
  next day (or week), against the base rate of all symbol-days going up;
- information coefficient (IC): the daily rank correlation between the bot's
  conviction and the next day's returns across symbols (0 = no skill);
- calibration: average forward return for each conviction bucket.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from .backtest import run_backtest
from .config import Settings
from .data import Bars, closes, truncate
from .strategies import StrategySpec
from .tuner import tune

HORIZONS = (1, 5, 20)  # next day, next week, next month


def _f(v, nd: int = 4):
    return None if v is None or not np.isfinite(v) else round(float(v), nd)


def forward_returns(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Return from the close of day d to the close ``horizon`` trading days later."""
    return close.shift(-horizon) / close - 1


def daily_ic(score: pd.DataFrame, fwd: pd.DataFrame, min_names: int = 5) -> pd.Series:
    """Spearman rank correlation between score and forward return, per day."""
    out = {}
    for d in score.index.intersection(fwd.index):
        s, r = score.loc[d], fwd.loc[d]
        ok = s.notna() & r.notna()
        s, r = s[ok], r[ok]
        if len(s) < min_names or s.nunique() < 2 or r.nunique() < 2:
            continue
        out[d] = s.rank().corr(r.rank())
    return pd.Series(out, dtype=float)


def prediction_stats(score: pd.DataFrame, close: pd.DataFrame, horizons=HORIZONS) -> dict:
    """Score predictions. ``score`` is dates x symbols; > 0 means 'own it'.

    The edge compares the picks with what the same symbols did on their own
    over the period ("expected" = each held symbol's own up-rate, weighted by
    how often it was held). That measures timing skill: always holding a
    steadier symbol (say SPY, which rises on more days than a single stock)
    scores zero, as it should. ``market_rate`` is the share of all
    symbol-days that rose, for reference.
    """
    score = score.reindex(columns=close.columns).fillna(0.0)
    out = {"days": int(len(score))}
    for h in horizons:
        fwd = forward_returns(close, h).reindex(score.index)
        known = fwd.notna()
        up = (fwd > 0) & known
        held = (score > 0) & known
        n_all, n_held = int(known.values.sum()), int(held.values.sum())
        market = float(up.values.sum() / n_all) if n_all else float("nan")
        own_rate = up.sum() / known.sum().replace(0, np.nan)  # each symbol's own up-rate
        base = float(np.nansum((held * own_rate).values) / n_held) if n_held else float("nan")
        hit = float(up.values[held.values].sum() / n_held) if n_held else float("nan")
        avg_held = float(np.nanmean(fwd[held].values)) if n_held else float("nan")
        avg_flat = float(np.nanmean(fwd[known & ~held].values)) if n_all - n_held else float("nan")
        ic = daily_ic(score, fwd)
        ic_t = float(ic.mean() / ic.std() * math.sqrt(len(ic))) if len(ic) > 2 and ic.std() > 0 else float("nan")
        out[f"h{h}"] = {
            "predictions": n_held, "observations": n_all,
            "held_share": _f(n_held / n_all) if n_all else None,
            "hit_rate": _f(hit), "base_rate": _f(base), "edge": _f(hit - base), "market_rate": _f(market),
            "avg_return_held": _f(avg_held, 5), "avg_return_not_held": _f(avg_flat, 5),
            "ic_mean": _f(ic.mean() if len(ic) else float("nan")), "ic_t": _f(ic_t, 2), "ic_days": int(len(ic)),
        }
    out["calibration"] = calibration(score, close, horizon=5 if 5 in horizons else max(horizons))
    return out


def calibration(score: pd.DataFrame, close: pd.DataFrame, horizon: int = 5, buckets: int = 5) -> list[dict]:
    """Average forward return for 'not held' and for conviction quintiles."""
    fwd = forward_returns(close, horizon).reindex(score.index)
    s, r = score.stack(), fwd.stack()
    df = pd.DataFrame({"s": s, "r": r}).dropna()
    rows = []
    flat = df[df.s <= 0]
    if len(flat):
        rows.append({"bucket": "Not held", "n": int(len(flat)), "avg_return": _f(flat.r.mean(), 5),
                     "hit_rate": _f((flat.r > 0).mean())})
    held = df[df.s > 0]
    if len(held) >= buckets * 10:
        q = pd.qcut(held.s.rank(method="first"), buckets, labels=False)
        for b in range(buckets):
            part = held[q == b]
            rows.append({"bucket": f"Q{b + 1}" + (" (lowest)" if b == 0 else " (highest)" if b == buckets - 1 else ""),
                         "n": int(len(part)), "avg_return": _f(part.r.mean(), 5), "hit_rate": _f((part.r > 0).mean()),
                         "conviction": [_f(part.s.min(), 3), _f(part.s.max(), 3)]})
    return rows


def daily_breakdown(res, close: pd.DataFrame) -> list[dict]:
    """Day-by-day results of a backtest run: the bot's and SPY's return that
    day, and how many of the bot's picks (made at the previous close) rose."""
    conv = res.conviction
    fwd = forward_returns(close, 1)
    idx = close.index
    spy = close["SPY"].pct_change() if "SPY" in close else None
    equity = res.equity
    prev_eq = 1.0
    rows = []
    for d in conv.index:
        i = idx.get_loc(d)
        if i + 1 >= len(idx):
            break
        nd = idx[i + 1]
        r = fwd.loc[d].dropna()
        s = conv.loc[d].reindex(r.index).fillna(0.0)
        picks = s[s > 0].index
        right = int((r[picks] > 0).sum())
        eq = float(equity.get(nd, np.nan))
        rows.append({
            "date": str(nd.date()),
            "bot": _f(eq / prev_eq - 1, 5) if np.isfinite(eq) else None,
            "spy": _f(spy.get(nd), 5) if spy is not None else None,
            "picks": int(len(picks)), "right": right,
            "hit_rate": _f(right / len(picks)) if len(picks) else None,
            "avg_pick": _f(r[picks].mean(), 5) if len(picks) else None,
            "avg_all": _f(r.mean(), 5) if len(r) else None,
            "up_share": _f((r > 0).mean()) if len(r) else None,
        })
        if np.isfinite(eq):
            prev_eq = eq
    return rows


def _metrics(res) -> dict:
    m = res.metrics()
    return {k: _f(v) for k, v in m.items()}


LABELS = {"h1": "next day", "h5": "next week", "h20": "next month"}


def verdict(is_m: dict, oos_m: dict, oos_pred: dict, strategies: dict | None = None,
            titles: dict | None = None, years_beating: dict | None = None) -> dict:
    """Plain-language read of the holdout, in two parts: do the results hold
    up (consistency), and are the predictions better than chance (skill)?
    Skill counts at the day, week or month horizon, but only with a positive
    rank correlation and, over several periods, only if most periods beat
    chance. Deliberately conservative."""
    s_is, s_oos = is_m.get("bot_sharpe") or 0.0, oos_m.get("bot_sharpe") or 0.0
    h1 = oos_pred.get("h1", {})
    edge, ic, ic_t = h1.get("edge") or 0.0, h1.get("ic_mean") or 0.0, h1.get("ic_t") or 0.0
    hit, base = h1.get("hit_rate"), h1.get("base_rate")

    if s_oos <= 0:
        consistency = ("critical", f"Lost money on a risk-adjusted basis after the cutoff (Sharpe {s_oos:.2f}).")
    elif s_is > 0 and s_oos < 0.5 * s_is:
        consistency = ("warning", f"Much weaker on unseen data (Sharpe {s_oos:.2f} vs {s_is:.2f} in training), "
                                  "so part of the backtest is likely overfitting.")
    else:
        consistency = ("good", f"Risk-adjusted results held up on unseen data (Sharpe {s_oos:.2f} vs {s_is:.2f} in training).")

    rates = f"{hit * 100:.1f}% vs a {base * 100:.1f}% base rate" if hit is not None and base is not None else "n/a"
    yb = years_beating or {}
    skilled = []
    for h, label in LABELS.items():
        x = oos_pred.get(h) or {}
        e, i = x.get("edge"), x.get("ic_mean")
        if e is None or i is None or x.get("hit_rate") is None:
            continue
        beat, n = yb.get(h), yb.get("years")
        if e >= 0.01 and i > 0.01 and (beat is None or not n or beat * 2 > n):
            skilled.append((e, h, label, x, beat, n))
    if skilled:
        e, h, label, x, beat, n = max(skilled, key=lambda s: s[0])
        skill = ("good", f"Its picks beat chance over the {label}: right {x['hit_rate'] * 100:.1f}% vs a "
                         f"{x['base_rate'] * 100:.1f}% base rate (IC {x['ic_mean']:.2f})"
                         + (f", in {beat} of {n} unseen periods." if n else "."))
    elif edge > -0.01 and ic > -0.02:
        skill = ("warning", f"Predictions are close to chance ({rates} on the next day; IC {ic:.2f}). Returns come mostly "
                            "from being invested with less risk, not from picking winners.")
    else:
        skill = ("critical", f"Its picks did worse than chance ({rates}; IC {ic:.2f}).")

    def consistent(s):
        # Over several unseen years, an edge only counts if most years beat chance.
        years, beat = s.get("years"), s.get("years_beating_chance")
        return years is None or beat is None or beat * 2 > years

    strong = sorted(((s.get("edge") or 0, n) for n, s in (strategies or {}).items()
                     if (s.get("predictions") or 0) >= 200 and (s.get("edge") or 0) >= 0.02 and consistent(s)),
                    reverse=True)
    lucky = [n for n, s in (strategies or {}).items()
             if (s.get("predictions") or 0) >= 200 and (s.get("edge") or 0) >= 0.02 and not consistent(s)]
    weak = [n for n, s in (strategies or {}).items() if (s.get("predictions") or 0) >= 200 and (s.get("edge") or 0) <= -0.01]
    extra = []
    titles = titles or {}
    if strong:
        extra.append("Clear edge: " + ", ".join(f"{titles.get(n, n)} (+{e * 100:.1f} pts)" for e, n in strong) + ".")
    if lucky:
        extra.append("Edge in only some years (not reliable): "
                     + ", ".join(f"{titles.get(n, n)} ({strategies[n]['years_beating_chance']} of {strategies[n]['years']})"
                                 for n in lucky) + ".")
    if weak:
        extra.append("Below chance: " + ", ".join(titles.get(n, n) for n in weak) + ".")
    order = {"good": 0, "warning": 1, "critical": 2}
    level = max(consistency[0], skill[0], key=order.get)
    return {"level": level, "consistency": {"level": consistency[0], "text": consistency[1]},
            "skill": {"level": skill[0], "text": skill[1]},
            "extra": " ".join(extra),
            "text": " ".join([consistency[1], skill[1], *extra]),
            "note": "One holdout period is a small sample; treat this as evidence, not proof. Paper results are the real test."}


def symbol_contributions(res, close: pd.DataFrame) -> pd.Series:
    """Each symbol's share of the bot's return over a backtest run: the weight
    held at each close times that symbol's next-day return, summed."""
    w = res.weights.reindex(columns=close.columns).fillna(0.0)
    nxt = close.pct_change().shift(-1).reindex(w.index).fillna(0.0)
    return (w * nxt).sum().sort_values()


def holdout_test(bars: Bars, settings: Settings, specs: list[StrategySpec], *, holdout_days: int = 252,
                 warmup: int = 300, prune: int = 0, keep: int = 0) -> dict:
    """Tune on data before the cutoff, freeze, and test on the rest.

    ``prune`` drops up to that many symbols that lost the bot money in the
    training period (never SPY, the benchmark) before the unseen period runs.
    ``keep`` instead keeps only the that-many symbols that made the bot the
    most in training (plus SPY). The choice uses training data only, so the
    test stays honest."""
    close = closes(bars)
    dates = close.index
    if len(dates) < warmup + holdout_days + 300:
        raise ValueError(f"need at least {warmup + holdout_days + 300} days of history for a {holdout_days}-day holdout")
    cut_i = len(dates) - holdout_days
    train_end, test_start = dates[cut_i - 1], dates[cut_i]
    train_bars = truncate(bars, train_end)

    params: dict[str, dict] = {}
    for r in tune(train_bars, {}, settings.learning, specs):
        if r.changed:
            params[r.strategy] = r.best
    is_res = run_backtest(train_bars, settings, params=params, specs=specs, start_after=warmup)
    is_contrib = symbol_contributions(is_res, closes(train_bars))
    dropped: list[str] = []
    if prune:
        losers = [s for s, v in is_contrib.items() if v < 0 and s != "SPY"]
        dropped = losers[:prune]
    if keep:
        best = [s for s in is_contrib.sort_values(ascending=False).index if s != "SPY"][:keep]
        dropped = [s for s in bars if s not in best and s != "SPY"]
    if dropped:
        bars = {s: b for s, b in bars.items() if s not in dropped}
        close = closes(bars)
    oos_res = run_backtest(bars, settings, params=params, specs=specs, start_after=cut_i - 1)
    oos_contrib = symbol_contributions(oos_res, close)

    is_dates = is_res.conviction.index
    oos_dates = oos_res.conviction.index
    per_strategy = {}
    for name, expo in oos_res.signals.items():
        st = prediction_stats(expo.reindex(oos_dates).fillna(0.0), close, horizons=(1, 20))
        per_strategy[name] = {**st["h1"], "hit_rate_20": st["h20"]["hit_rate"], "base_rate_20": st["h20"]["base_rate"],
                              "edge_20": st["h20"]["edge"],
                              "avg_weight": _f(oos_res.ensemble[name].mean() if name in oos_res.ensemble else 0)}
    is_pred = prediction_stats(is_res.conviction, closes(train_bars))
    oos_pred = prediction_stats(oos_res.conviction, close)
    is_m, oos_m = _metrics(is_res), _metrics(oos_res)
    curve = (oos_res.equity.rename("bot").to_frame().join(oos_res.benchmark.rename("benchmark")))
    curve = curve / curve.iloc[0]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "holdout_days": holdout_days,
        "train": {"start": str(is_dates[0].date()), "end": str(train_end.date())},
        "test": {"start": str(test_start.date()), "end": str(dates[-1].date())},
        "params": params,
        "dropped": dropped,
        "symbols": {s: {"train": _f(is_contrib.get(s), 5), "test": _f(oos_contrib.get(s), 5)}
                    for s in sorted(set(is_contrib.index) | set(oos_contrib.index))},
        "in_sample": {"metrics": is_m, "predictions": is_pred},
        "out_of_sample": {"metrics": oos_m, "predictions": oos_pred, "strategies": per_strategy,
                          "daily": daily_breakdown(oos_res, close),
                          "curve": {"dates": [str(d.date()) for d in curve.index],
                                    "bot": [round(v, 5) for v in curve["bot"]],
                                    "benchmark": [round(v, 5) for v in curve["benchmark"]]}},
        "verdict": verdict(is_m, oos_m, oos_pred, per_strategy, {s.id: s.display for s in specs}),
    }


def _mean(values):
    vals = [v for v in values if v is not None and np.isfinite(v)]
    return float(np.mean(vals)) if vals else None


def walk_forward_test(bars: Bars, settings: Settings, specs: list[StrategySpec], *, folds: int = 3, prune: int = 0, keep: int = 0,
                      test_days: int = 252) -> dict:
    """Several holdout tests, one per year, each trained only on data before
    that year. Consistency across years matters more than any single year."""
    close = closes(bars)
    dates = close.index
    reports = []
    for k in range(folds):
        end_i = len(dates) - k * test_days
        fold_bars = truncate(bars, dates[end_i - 1])
        try:
            reports.append(holdout_test(fold_bars, settings, specs, holdout_days=test_days, prune=prune, keep=keep))
        except ValueError:
            break  # not enough history for an older fold
    if not reports:
        raise ValueError("not enough history for even one holdout year")
    reports.reverse()  # oldest first

    def avg_metrics(key):
        keys = reports[0][key]["metrics"].keys()
        return {k: _f(_mean([r[key]["metrics"][k] for r in reports])) for k in keys}

    def avg_preds(key):
        out = {}
        for h in HORIZONS:
            hk = f"h{h}"
            fields = [f for f in reports[0][key]["predictions"][hk] if f not in ("predictions", "observations", "ic_days")]
            out[hk] = {f: _f(_mean([r[key]["predictions"][hk][f] for r in reports]), 5) for f in fields}
            out[hk]["predictions"] = int(sum(r[key]["predictions"][hk]["predictions"] for r in reports))
        return out

    names = list(reports[-1]["out_of_sample"]["strategies"])
    strategies = {}
    for n in names:
        rows = [r["out_of_sample"]["strategies"].get(n) for r in reports if n in r["out_of_sample"]["strategies"]]
        strategies[n] = {
            "hit_rate": _f(_mean([x["hit_rate"] for x in rows])), "base_rate": _f(_mean([x["base_rate"] for x in rows])),
            "edge": _f(_mean([x["edge"] for x in rows])), "ic_mean": _f(_mean([x["ic_mean"] for x in rows])),
            "edge_20": _f(_mean([x.get("edge_20") for x in rows])),
            "predictions": int(sum(x["predictions"] for x in rows)),
            "years": len(rows),
            "years_beating_chance": int(sum((x["edge"] or 0) > 0 for x in rows)),
            "years_beating_chance_20": int(sum((x.get("edge_20") or 0) > 0 for x in rows)),
            "avg_weight": _f(_mean([x["avg_weight"] for x in rows])),
        }
    is_m, oos_m = avg_metrics("in_sample"), avg_metrics("out_of_sample")
    oos_p = avg_preds("out_of_sample")
    summary = {
        "in_sample": {"metrics": is_m, "predictions": avg_preds("in_sample")},
        "out_of_sample": {"metrics": oos_m, "predictions": oos_p, "strategies": strategies},
        "years": len(reports),
        "years_profitable": int(sum((r["out_of_sample"]["metrics"]["bot_total_return"] or 0) > 0 for r in reports)),
        "years_beating_chance": int(sum((r["out_of_sample"]["predictions"]["h1"]["edge"] or 0) > 0 for r in reports)),
        "picks_share": oos_p["h1"].get("held_share"),
    }
    beating = {"years": len(reports)}
    for h in HORIZONS:
        beating[f"h{h}"] = int(sum(
            (r["out_of_sample"]["predictions"][f"h{h}"]["edge"] or 0) > 0
            and (r["out_of_sample"]["predictions"][f"h{h}"]["ic_mean"] or 0) > 0 for r in reports))
        summary[f"years_beating_chance_{h}d"] = beating[f"h{h}"]
    titles = {s.id: s.display for s in specs}
    v = verdict(is_m, oos_m, oos_p, strategies, titles, beating)
    v["note"] = (f"{len(reports)} unseen periods are still a small sample, all from one kind of market; "
                 "treat this as evidence, not proof. Paper results are the real test.")
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": "walk_forward",
        "test_days": test_days,
        "folds": reports,
        "summary": summary,
        "verdict": v,
    }


def format_walk_forward(rep: dict) -> str:
    def pct(v):
        return "—" if v is None else f"{v * 100:+.1f}%"

    def rate(v):
        return "—" if v is None else f"{v * 100:.1f}%"

    def num(v):
        return "—" if v is None else f"{v:.2f}"

    lines = [f"Walk-forward accuracy test: {rep['summary']['years']} unseen years, each trained only on earlier data"]
    for r in rep["folds"]:
        m, p = r["out_of_sample"]["metrics"], r["out_of_sample"]["predictions"]
        lines.append(f"  {r['test']['start']} → {r['test']['end']}: return {pct(m['bot_total_return'])} vs SPY "
                     f"{pct(m['benchmark_total_return'])} | Sharpe {num(m['bot_sharpe'])} | max DD {pct(m['bot_max_drawdown'])} | "
                     f"next-day hit {rate(p['h1']['hit_rate'])} vs {rate(p['h1']['base_rate'])} | "
                     f"5-day {rate(p['h5']['hit_rate'])} vs {rate(p['h5']['base_rate'])} | "
                     f"20-day {rate(p['h20']['hit_rate'])} vs {rate(p['h20']['base_rate'])} | IC {num(p['h1']['ic_mean'])}")
    s = rep["summary"]["out_of_sample"]
    lines.append(f"  Average unseen year: return {pct(s['metrics']['bot_total_return'])}, Sharpe {num(s['metrics']['bot_sharpe'])}, "
                 f"edge next day {pct(s['predictions']['h1']['edge'])}, week {pct(s['predictions']['h5']['edge'])}, "
                 f"month {pct(s['predictions']['h20']['edge'])}")
    lines.append("  Strategies (edge next day / next month, years beating chance):")
    for n, x in s["strategies"].items():
        lines.append(f"    {n:16} {pct(x['edge'])} {x['years_beating_chance']}/{x['years']}   "
                     f"{pct(x.get('edge_20'))} {x.get('years_beating_chance_20', 0)}/{x['years']}   "
                     f"avg weight {rate(x['avg_weight'])}")
    lines.append(f"  Verdict: {rep['verdict']['text']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- live tracker

class PredictionLog:
    """The bot's live predictions, one snapshot per New York trading day (the
    last check of the day wins), kept in a small JSON file."""

    def __init__(self, path: str, keep_days: int = 500):
        self.path = path
        self.keep_days = keep_days
        self.days: dict[str, dict] = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.days = json.load(f)
        except (OSError, json.JSONDecodeError):
            self.days = {}

    def record(self, day: str, at: str, mode: str, rows: dict[str, dict]) -> None:
        self.days[day] = {"at": at, "mode": mode, "symbols": rows}
        for old in sorted(self.days)[:-self.keep_days]:
            del self.days[old]
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.days, f)
        os.replace(tmp, self.path)

    def evaluate(self, close: pd.DataFrame, horizons=HORIZONS) -> dict:
        """Score recorded predictions whose outcomes are known. The entry price
        is the live price at prediction time; the exit is the close h days later."""
        if not self.days:
            return {"days_recorded": 0}
        idx = {d.date().isoformat(): i for i, d in enumerate(close.index)}
        out = {"days_recorded": len(self.days), "first_day": min(self.days), "last_day": max(self.days)}
        for h in horizons:
            score_rows, fwd_rows = {}, {}
            for day, snap in self.days.items():
                i = idx.get(day)
                if i is None or i + h >= len(close.index):
                    continue
                later = close.iloc[i + h]
                s, r = {}, {}
                for sym, row in snap["symbols"].items():
                    px = row.get("price")
                    if sym in later.index and px and np.isfinite(later[sym]):
                        s[sym] = row.get("conviction", 0.0)
                        r[sym] = later[sym] / px - 1
                score_rows[pd.Timestamp(day)] = s
                fwd_rows[pd.Timestamp(day)] = r
            score, fwd = pd.DataFrame(score_rows).T, pd.DataFrame(fwd_rows).T
            if h == 1:
                daily = []
                for day in sorted(score_rows, reverse=True):
                    s, r = pd.Series(score_rows[day], dtype=float), pd.Series(fwd_rows[day], dtype=float)
                    picks = s[s > 0].index
                    right = int((r[picks] > 0).sum())
                    daily.append({"date": str(day.date()), "mode": self.days[str(day.date())].get("mode"),
                                  "picks": int(len(picks)), "right": right,
                                  "hit_rate": _f(right / len(picks)) if len(picks) else None,
                                  "avg_pick": _f(r[picks].mean(), 5) if len(picks) else None,
                                  "avg_all": _f(r.mean(), 5) if len(r) else None,
                                  "up_share": _f((r > 0).mean()) if len(r) else None,
                                  "top": [sym for sym, _ in sorted(s[s > 0].items(), key=lambda x: -x[1])[:5]]})
                pending = [d for d in sorted(self.days, reverse=True) if pd.Timestamp(d) not in score_rows]
                out["daily"] = [{"date": d, "mode": self.days[d].get("mode"), "pending": True,
                                 "picks": sum(1 for v in self.days[d]["symbols"].values() if v.get("conviction", 0) > 0)}
                                for d in pending] + daily
            if score.empty:
                out[f"h{h}"] = {"days": 0}
                continue
            known = fwd.notna()
            held = (score.fillna(0) > 0) & known
            up = (fwd > 0) & known
            n_all, n_held = int(known.values.sum()), int(held.values.sum())
            own_rate = up.sum() / known.sum().replace(0, np.nan)  # same fair baseline as the backtest
            ic = daily_ic(score, fwd)
            out[f"h{h}"] = {
                "days": int(len(score)), "predictions": n_held, "observations": n_all,
                "hit_rate": _f(up.values[held.values].sum() / n_held) if n_held else None,
                "base_rate": _f(np.nansum((held * own_rate).values) / n_held) if n_held else None,
                "market_rate": _f(up.values.sum() / n_all) if n_all else None,
                "avg_return_held": _f(np.nanmean(fwd[held].values), 5) if n_held else None,
                "ic_mean": _f(ic.mean()) if len(ic) else None, "ic_days": int(len(ic)),
            }
            h_out = out[f"h{h}"]
            if h_out.get("hit_rate") is not None and h_out.get("base_rate") is not None:
                h_out["edge"] = _f(h_out["hit_rate"] - h_out["base_rate"])
        return out


def format_report(rep: dict) -> str:
    """Text version for the command line."""
    def pct(v):
        return "—" if v is None else f"{v * 100:+.1f}%"

    def rate(v):
        return "—" if v is None else f"{v * 100:.1f}%"

    def num(v):
        return "—" if v is None else f"{v:.2f}"

    lines = [f"Holdout test: trained {rep['train']['start']} → {rep['train']['end']}, "
             f"tested {rep['test']['start']} → {rep['test']['end']} (unseen)"]
    for label, key in (("Training (in sample)", "in_sample"), ("Unseen (out of sample)", "out_of_sample")):
        m, p = rep[key]["metrics"], rep[key]["predictions"]["h1"]
        lines.append(f"  {label:24} return {pct(m['bot_total_return'])} vs SPY {pct(m['benchmark_total_return'])} | "
                     f"Sharpe {num(m['bot_sharpe'])} | max DD {pct(m['bot_max_drawdown'])} | "
                     f"hit rate {rate(p['hit_rate'])} vs base {rate(p['base_rate'])} | IC {num(p['ic_mean'])}")
    lines.append("  Per strategy on unseen data (next-day hit rate vs base):")
    for name, s in rep["out_of_sample"]["strategies"].items():
        lines.append(f"    {name:16} {rate(s['hit_rate'])} vs {rate(s['base_rate'])}  (edge {pct(s['edge'])}, "
                     f"{s['predictions']} predictions)")
    lines.append(f"  Verdict: {rep['verdict']['text']}")
    lines.append(f"  {rep['verdict']['note']}")
    return "\n".join(lines)
