"""Risk management: position sizing and the circuit breakers that make the
bot correct itself when things go wrong."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .config import RiskLimits


INDEX_FUNDS = ("SPY", "QQQ", "DIA", "IWM", "MDY", "VTI", "VOO")


def size_positions(conviction: pd.Series, vols: pd.Series, limits: RiskLimits) -> pd.Series:
    """Turn 0..1 conviction per symbol into portfolio weights.

    Each symbol gets an equal slice of the volatility budget, so a calm ETF
    gets a bigger position than a jumpy single stock. Weights are capped per
    symbol and in total.
    """
    # Split the risk budget across every symbol, or (size_by_active) only across
    # the ones the bot actually wants, so a selective bot uses its budget.
    n = max(int((conviction > 0).sum()) if limits.size_by_active else len(conviction), 1)
    vols = vols.reindex(conviction.index)
    fallback = vols.median() if vols.notna().any() else 0.25
    vols = vols.fillna(fallback).clip(lower=0.05)
    # Treat positions as roughly 50% correlated when splitting the budget.
    per_symbol_vol = limits.target_portfolio_vol / np.sqrt(n * 0.5 + 0.5)
    raw = conviction * (per_symbol_vol / vols)
    # Broad index funds are diversified on their own, so they may take more.
    caps = pd.Series(limits.max_position, index=raw.index)
    caps[caps.index.isin(INDEX_FUNDS)] = max(limits.max_position, limits.max_index_position)
    weights = raw.clip(upper=caps).fillna(0.0)
    gross = weights.sum()
    if gross > limits.max_gross:
        weights *= limits.max_gross / gross
    return weights[weights > 1e-4]


@dataclass
class Throttle:
    multiplier: float
    reasons: list[str] = field(default_factory=list)


def throttle(
    equity: float,
    peak_equity: float,
    last_equity: float | None,
    limits: RiskLimits,
    ai_multiplier: float = 1.0,
    halt: bool = False,
) -> Throttle:
    """How much of the normal exposure the bot may take right now."""
    reasons: list[str] = []
    mult = 1.0
    if halt:
        return Throttle(0.0, ["manual halt switch is on"])
    drawdown = equity / peak_equity - 1 if peak_equity > 0 else 0.0
    if drawdown <= -limits.drawdown_halt:
        return Throttle(0.0, [f"drawdown {drawdown:.1%} hit the {limits.drawdown_halt:.0%} halt limit"])
    if drawdown <= -limits.drawdown_reduce:
        mult *= 0.5
        reasons.append(f"drawdown {drawdown:.1%} past {limits.drawdown_reduce:.0%}: exposure halved")
    if last_equity and last_equity > 0:
        day = equity / last_equity - 1
        if day <= -limits.daily_loss_limit:
            mult *= 0.5
            reasons.append(f"lost {day:.1%} in a day: exposure halved")
    ai = float(np.clip(ai_multiplier, 0.0, 1.0))
    if ai < 1.0:
        mult *= ai
        reasons.append(f"AI review set risk to {ai:.0%}")
    return Throttle(mult, reasons)
