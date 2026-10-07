"""Compare ways to improve accuracy on the same unseen years.

    python -m tradenexus experiment

Each variant is a change to the strategy set or settings. Every variant runs
the same walk-forward test (each test year trained only on earlier data), so
the comparison is fair. A change is only worth adopting if it helps in most
years, not just on average: one lucky year can make anything look good, and
trying many variants is itself a way of overfitting.
"""

from __future__ import annotations

import copy
from dataclasses import replace

from .accuracy import walk_forward_test
from .config import Settings
from .data import Bars
from .strategies import StrategySpec, default_specs, free_slot


def _plus(specs: list[StrategySpec], *types: str) -> list[StrategySpec]:
    out = [copy.deepcopy(s) for s in specs]
    for t in types:
        out.append(StrategySpec(id=t, type=t, slot=free_slot(out)))
    return out


def _without(specs: list[StrategySpec], *ids: str) -> list[StrategySpec]:
    return [copy.deepcopy(s) for s in specs if s.id not in ids]


def _plus_relative(specs: list[StrategySpec]) -> list[StrategySpec]:
    out = [copy.deepcopy(s) for s in specs]
    out.append(StrategySpec(id="pooled_rel", type="pooled", label="Cross-sectional (relative)",
                            params={"relative": 1}, slot=free_slot(out)))
    return out


def variants(base_specs: list[StrategySpec], settings: Settings) -> list[tuple[str, list[StrategySpec], Settings]]:
    regime = replace(settings, risk=replace(settings.risk, regime_cut=0.5))
    return [
        ("Current bot", base_specs, settings),
        ("+ Cross-sectional model", _plus(base_specs, "pooled"), settings),
        ("+ Bollinger reversion", _plus(base_specs, "bollinger"), settings),
        ("+ Regime filter", base_specs, regime),
        ("+ Cross-sectional + regime", _plus(base_specs, "pooled"), regime),
        ("Cross-sectional replaces learned", _plus(_without(base_specs, "learned"), "pooled"), settings),
        ("+ Cross-sectional, relative target", _plus_relative(base_specs), settings),
        ("Relative cross-sectional replaces learned", _plus_relative(_without(base_specs, "learned")), settings),
    ]


def compare(bars: Bars, settings: Settings, base_specs: list[StrategySpec] | None = None, *,
            folds: int = 3, test_days: int = 252, only: list[str] | None = None, progress=print) -> list[dict]:
    rows = []
    for name, specs, s in variants(base_specs or default_specs(), settings):
        if only and name not in only:
            continue
        progress(f"Testing: {name}...")
        rep = walk_forward_test(bars, s, specs, folds=folds, test_days=test_days)
        sm = rep["summary"]
        rows.append({
            "variant": name,
            "strategies": [x.id for x in specs if x.enabled],
            "regime_cut": s.risk.regime_cut,
            "years": sm["years"],
            "return": sm["out_of_sample"]["metrics"]["bot_total_return"],
            "spy_return": sm["out_of_sample"]["metrics"]["benchmark_total_return"],
            "sharpe": sm["out_of_sample"]["metrics"]["bot_sharpe"],
            "max_dd": sm["out_of_sample"]["metrics"]["bot_max_drawdown"],
            "edge_1d": sm["out_of_sample"]["predictions"]["h1"]["edge"],
            "edge_5d": sm["out_of_sample"]["predictions"]["h5"]["edge"],
            "edge_20d": sm["out_of_sample"]["predictions"]["h20"]["edge"],
            "ic": sm["out_of_sample"]["predictions"]["h1"]["ic_mean"],
            "years_beating_chance": sm["years_beating_chance"],
            "per_year": [
                {"test": f["test"], "sharpe": f["out_of_sample"]["metrics"]["bot_sharpe"],
                 "return": f["out_of_sample"]["metrics"]["bot_total_return"],
                 "edge_1d": f["out_of_sample"]["predictions"]["h1"]["edge"],
                 "edge_5d": f["out_of_sample"]["predictions"]["h5"]["edge"]}
                for f in rep["folds"]
            ],
            "verdict": rep["verdict"]["text"],
        })
    return rows


def format_table(rows: list[dict]) -> str:
    def pct(v):
        return "     —" if v is None else f"{v * 100:+6.1f}%"

    def num(v):
        return "   —" if v is None else f"{v:5.2f}"

    head = (f"{'Variant':42} {'Return':>7} {'SPY':>7} {'Sharpe':>6} {'MaxDD':>7} {'Edge1d':>7} {'Edge5d':>7} "
            f"{'Edge20d':>7} {'IC':>5}  Yrs>chance")
    lines = ["Average unseen year (walk-forward):", head, "-" * len(head)]
    for r in rows:
        lines.append(f"{r['variant']:42} {pct(r['return'])} {pct(r['spy_return'])} {num(r['sharpe'])} {pct(r['max_dd'])} "
                     f"{pct(r['edge_1d'])} {pct(r['edge_5d'])} {pct(r.get('edge_20d'))} {num(r['ic'])}  "
                     f"{r['years_beating_chance']}/{r['years']}")
    lines.append("")
    lines.append("Sharpe by year:")
    for r in rows:
        lines.append(f"  {r['variant']:42} " + "  ".join(
            f"{y['test']['start'][:4]}-{y['test']['end'][2:4]}: {num(y['sharpe'])}" for y in r["per_year"]))
    return "\n".join(lines)
