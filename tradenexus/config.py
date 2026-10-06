"""Settings for the bot, read from environment variables.

Paper trading is the default and the only mode that runs unless live trading
is explicitly unlocked (see ``LIVE_UNLOCK_PHRASE``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

LIVE_UNLOCK_PHRASE = "yes-i-understand-real-money-is-at-risk"

DEFAULT_UNIVERSE = [
    # Broad index ETFs
    "SPY", "QQQ", "IWM", "DIA",
    # Sector ETFs
    "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU",
    # Diversifiers
    "TLT", "GLD",
    # Large, liquid single names
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META",
]


@dataclass
class RiskLimits:
    # Annualised volatility the whole portfolio aims for.
    target_portfolio_vol: float = 0.12
    # Largest share of equity any one symbol may take.
    max_position: float = 0.15
    # Sum of all long positions as a share of equity (1.0 = no leverage).
    max_gross: float = 1.0
    # Skip trades smaller than this share of equity, to avoid churn.
    min_trade: float = 0.02
    # Drawdown from peak equity at which exposure is halved.
    drawdown_reduce: float = 0.10
    # Drawdown from peak equity at which the bot goes to cash.
    drawdown_halt: float = 0.20
    # A one-day loss larger than this halves exposure for the next session.
    daily_loss_limit: float = 0.03


@dataclass
class LearningConfig:
    # Trading days of strategy returns used to score and weight strategies.
    score_window: int = 63
    # How strongly the ensemble prefers its best strategies.
    temperature: float = 1.5
    # A strategy whose rolling Sharpe drops below this is benched (it keeps
    # shadow trading and comes back once its score recovers).
    bench_sharpe: float = -0.5
    # Smallest weight an active strategy keeps, so it is never starved of data.
    min_weight: float = 0.05
    # Parameter retuning: years of history used, and how much better a new
    # parameter set must score before it replaces the current one.
    tune_years: float = 3.0
    tune_validation_days: int = 126
    tune_margin: float = 0.15


@dataclass
class Settings:
    alpaca_key: str = ""
    alpaca_secret: str = ""
    paper: bool = True
    universe: list[str] = field(default_factory=lambda: list(DEFAULT_UNIVERSE))
    risk: RiskLimits = field(default_factory=RiskLimits)
    learning: LearningConfig = field(default_factory=LearningConfig)
    anthropic_model: str = "claude-opus-5-5"
    ai_review_enabled: bool = True
    halt: bool = False
    state_backend: str = "local"  # "local" or "supabase"
    state_path: str = ".tradenexus/state.json"
    supabase_url: str = ""
    supabase_key: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        live_requested = env.get("TRADENEXUS_LIVE_TRADING", "") == LIVE_UNLOCK_PHRASE
        universe = env.get("TRADENEXUS_UNIVERSE")
        return cls(
            alpaca_key=env.get("ALPACA_API_KEY", ""),
            alpaca_secret=env.get("ALPACA_SECRET_KEY", ""),
            paper=not live_requested,
            universe=[s.strip().upper() for s in universe.split(",") if s.strip()]
            if universe
            else list(DEFAULT_UNIVERSE),
            anthropic_model=env.get("TRADENEXUS_AI_MODEL", "claude-opus-5-5"),
            ai_review_enabled=env.get("TRADENEXUS_AI_REVIEW", "on") != "off",
            halt=env.get("TRADENEXUS_HALT", "") in ("1", "true", "yes"),
            state_backend=env.get("TRADENEXUS_STATE", "supabase" if env.get("SUPABASE_URL") else "local"),
            state_path=env.get("TRADENEXUS_STATE_PATH", ".tradenexus/state.json"),
            supabase_url=env.get("SUPABASE_URL", ""),
            supabase_key=env.get("SUPABASE_SERVICE_ROLE_KEY", ""),
        )
