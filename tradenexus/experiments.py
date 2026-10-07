"""Compare ways to improve accuracy on the same unseen years.

    python -m tradenexus experiment
    python -m tradenexus experiment --only "Current bot" "Rotation only"

Each variant is a change to the strategy set, the settings or the universe.
Every variant runs the same walk-forward test (each test year trained only on
earlier data), so the comparison is fair. A change is only worth adopting if
it helps in most years, not just on average: one lucky year can make anything
look good, and trying many variants is itself a way of overfitting.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace

from .accuracy import walk_forward_test
from .config import ETF_UNIVERSE, Settings
from .strategies import StrategySpec, default_specs, free_slot


@dataclass
class Variant:
    name: str
    specs: list[StrategySpec]
    settings: Settings
    universe: list[str] | None = None  # None = the configured universe
    prune: int = 0  # drop up to N symbols that lost money in training (walk-forward)
    keep: int = 0  # keep only the N symbols that made the most in training (plus SPY)


def _plus(specs: list[StrategySpec], *types: str, params: dict | None = None) -> list[StrategySpec]:
    out = [copy.deepcopy(s) for s in specs]
    for t in types:
        out.append(StrategySpec(id=t, type=t, params=dict(params or {}), slot=free_slot(out)))
    return out


def _without(specs: list[StrategySpec], *ids: str) -> list[StrategySpec]:
    return [copy.deepcopy(s) for s in specs if s.id not in ids]


def _only(*types: str) -> list[StrategySpec]:
    return [StrategySpec(id=t, type=t, slot=i) for i, t in enumerate(types)]


def _relative(specs: list[StrategySpec]) -> list[StrategySpec]:
    out = [copy.deepcopy(s) for s in specs]
    out.append(StrategySpec(id="pooled_rel", type="pooled", label="Cross-sectional (relative)",
                            params={"relative": 1}, slot=free_slot(out)))
    return out


def variants(base: list[StrategySpec], settings: Settings) -> list[Variant]:
    regime = replace(settings, risk=replace(settings.risk, regime_cut=0.5))
    etfs = replace(settings, universe=list(ETF_UNIVERSE))
    full = replace(settings, risk=replace(settings.risk, size_by_active=True, max_index_position=0.6))
    orig = replace(settings, risk=replace(settings.risk, size_by_active=False, max_index_position=0.15))
    etfs_full = replace(etfs, risk=full.risk)
    return [
        Variant("Original four", _only("mean_reversion", "learned", "trend", "breakout"), orig),
        Variant("Accurate mode", _only("mean_reversion", "index_core"), full),
        Variant("Accurate mode, drop 3 worst symbols", _only("mean_reversion", "index_core"), full, prune=3),
        Variant("Accurate mode, drop 5 worst symbols", _only("mean_reversion", "index_core"), full, prune=5),
        Variant("Accurate mode, drop every losing symbol", _only("mean_reversion", "index_core"), full, prune=99),
        Variant("Accurate mode, keep 10 best symbols", _only("mean_reversion", "index_core"), full, keep=10),
        Variant("Accurate mode, keep 5 best symbols", _only("mean_reversion", "index_core"), full, keep=5),
        Variant("Mean reversion only, full sizing", _only("mean_reversion"), full),
        Variant("Dip rotation only, ETF universe, full sizing", _only("dip_rotation"), etfs_full, list(ETF_UNIVERSE)),
        Variant("Dip rotation + mean reversion, full sizing", _only("dip_rotation", "mean_reversion"), full),
        Variant("Current bot", base, settings),
        Variant("+ Cross-sectional model", _plus(base, "pooled"), settings),
        Variant("+ Bollinger reversion", _plus(base, "bollinger"), settings),
        Variant("+ Regime filter", base, regime),
        Variant("+ Cross-sectional + regime", _plus(base, "pooled"), regime),
        Variant("Cross-sectional replaces learned", _plus(_without(base, "learned"), "pooled"), settings),
        Variant("+ Cross-sectional, relative target", _relative(base), settings),
        Variant("Relative cross-sectional replaces learned", _relative(_without(base, "learned")), settings),
        Variant("Rotation only", _only("rotation"), settings),
        Variant("Current bot + rotation", _plus(base, "rotation"), settings),
        Variant("Current bot, ETF universe", base, etfs, list(ETF_UNIVERSE)),
        Variant("Rotation only, ETF universe", _only("rotation"), etfs, list(ETF_UNIVERSE)),
        Variant("Rotation + mean reversion, ETF universe", _only("rotation", "mean_reversion"), etfs, list(ETF_UNIVERSE)),
        Variant("Current bot + rotation, ETF universe", _plus(base, "rotation"), etfs, list(ETF_UNIVERSE)),
        Variant("Mean reversion only", _only("mean_reversion"), settings),
        Variant("Dip rotation only", _only("dip_rotation"), settings),
        Variant("Dip rotation + mean reversion", _only("dip_rotation", "mean_reversion"), settings),
        Variant("Current bot + dip rotation", _plus(base, "dip_rotation"), settings),
        Variant("Mean reversion only, ETF universe", _only("mean_reversion"), etfs, list(ETF_UNIVERSE)),
        Variant("Dip rotation only, ETF universe", _only("dip_rotation"), etfs, list(ETF_UNIVERSE)),
        Variant("Dip rotation + mean reversion, ETF universe", _only("dip_rotation", "mean_reversion"), etfs, list(ETF_UNIVERSE)),
        Variant("Mean reversion + index core", _only("mean_reversion", "index_core"), settings),
        Variant("Mean reversion + index core + learned", _only("mean_reversion", "index_core", "learned"), settings),
        Variant("Mean reversion + index core, full sizing", _only("mean_reversion", "index_core"), full),
        Variant("Current bot, full sizing", base, full),
    ]


def compare(load_bars, settings: Settings, base_specs: list[StrategySpec] | None = None, *,
            folds: int = 3, test_days: int = 252, only: list[str] | None = None, progress=print) -> list[dict]:
    """``load_bars(universe)`` returns daily bars for a list of symbols (or a
    dict of bars may be passed for the configured universe only)."""
    cache: dict[tuple, dict] = {}

    def bars_for(universe):
        if isinstance(load_bars, dict):
            return load_bars
        key = tuple(universe or settings.universe)
        if key not in cache:
            cache[key] = load_bars(list(key))
        return cache[key]

    rows = []
    for v in variants(base_specs or default_specs(), settings):
        if only and v.name not in only:
            continue
        progress(f"Testing: {v.name}...")
        rep = walk_forward_test(bars_for(v.universe), v.settings, v.specs, folds=folds, test_days=test_days, prune=v.prune, keep=v.keep)
        sm = rep["summary"]
        p = sm["out_of_sample"]["predictions"]
        rows.append({
            "variant": v.name,
            "strategies": [x.id for x in v.specs if x.enabled],
            "universe": len(v.universe or settings.universe),
            "regime_cut": v.settings.risk.regime_cut,
            "years": sm["years"],
            "return": sm["out_of_sample"]["metrics"]["bot_total_return"],
            "spy_return": sm["out_of_sample"]["metrics"]["benchmark_total_return"],
            "sharpe": sm["out_of_sample"]["metrics"]["bot_sharpe"],
            "max_dd": sm["out_of_sample"]["metrics"]["bot_max_drawdown"],
            "edge_1d": p["h1"]["edge"], "edge_5d": p["h5"]["edge"], "edge_20d": p["h20"]["edge"],
            "ic": p["h1"]["ic_mean"], "ic_20d": p["h20"]["ic_mean"],
            "picks_share": sm.get("picks_share"),
            "years_beating_chance": sm["years_beating_chance"],
            "years_beating_chance_20d": sm.get("years_beating_chance_20d"),
            "per_year": [
                {"test": f["test"], "sharpe": f["out_of_sample"]["metrics"]["bot_sharpe"],
                 "return": f["out_of_sample"]["metrics"]["bot_total_return"],
                 "edge_1d": f["out_of_sample"]["predictions"]["h1"]["edge"],
                 "edge_20d": f["out_of_sample"]["predictions"]["h20"]["edge"],
                 "ic_20d": f["out_of_sample"]["predictions"]["h20"]["ic_mean"]}
                for f in rep["folds"]
            ],
            "verdict": rep["verdict"]["text"],
            "dropped": [f.get("dropped", []) for f in rep["folds"]],
            "symbols": [f.get("symbols", {}) for f in rep["folds"]],
        })
    return rows


def format_table(rows: list[dict]) -> str:
    def pct(v):
        return "     —" if v is None else f"{v * 100:+6.1f}%"

    def num(v):
        return "   —" if v is None else f"{v:5.2f}"

    head = (f"{'Variant':42} {'N':>3} {'Return':>7} {'SPY':>7} {'Sharpe':>6} {'MaxDD':>7} {'Edge1d':>7} "
            f"{'Edge20d':>7} {'IC1d':>5} {'IC20d':>5} {'Held':>5}  Yrs>chance 1d/20d")
    lines = ["Average unseen year (walk-forward):", head, "-" * len(head)]
    for r in rows:
        held = "  —" if r.get("picks_share") is None else f"{r['picks_share'] * 100:4.0f}%"
        lines.append(f"{r['variant']:42} {r['universe']:>3} {pct(r['return'])} {pct(r['spy_return'])} {num(r['sharpe'])} "
                     f"{pct(r['max_dd'])} {pct(r['edge_1d'])} {pct(r.get('edge_20d'))} {num(r['ic'])} "
                     f"{num(r.get('ic_20d'))} {held}  {r['years_beating_chance']}/{r['years']} "
                     f"{r.get('years_beating_chance_20d', '—')}/{r['years']}")
    lines.append("")
    lines.append("By year (Sharpe | 20-day edge):")
    for r in rows:
        lines.append(f"  {r['variant']:42} " + "  ".join(
            f"{y['test']['start'][:4]}-{y['test']['end'][2:4]}: {num(y['sharpe'])} | {pct(y['edge_20d'])}"
            for y in r["per_year"]))
    return "\n".join(lines)
