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


# A broad set of long-lived, liquid ETFs across sectors, industries, countries,
# bonds, commodities and real estate. Ranking strategies need a wide field to
# choose from, and ETFs don't have the survivorship bias of today's stock lists.
ETF_UNIVERSE = [
    "SPY", "QQQ", "IWM", "DIA", "MDY",
    "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU", "XLB", "XLRE",
    "SMH", "XBI", "KRE", "ITB", "XOP",
    "EFA", "EEM", "EWJ", "EWG", "EWU", "EWZ", "FXI", "EWY", "EWT", "EWC", "INDA",
    "TLT", "IEF", "SHY", "LQD", "HYG", "TIP",
    "GLD", "SLV", "DBC", "VNQ",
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
    # Market regime filter: when SPY closes below its 200-day average, scale
    # exposure by regime_cut (0.5 = half). Off when regime_cut is 1.0.
    regime_cut: float = 1.0
    # Largest share a broad index fund (SPY, QQQ, ...) may take; never below max_position.
    max_index_position: float = 0.6
    # Split the volatility budget across the symbols the bot wants rather than
    # the whole universe, so a selective strategy set uses its budget.
    size_by_active: bool = True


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
class LiveControls:
    """How the live service trades. Set from the dashboard; saved in state."""

    # Watch only computes decisions and logs the orders it would send.
    mode: str = "watch"  # "watch" or "paper"
    # Most money the bot may have invested at once (its own sizing budget).
    capital_usd: float = 10_000.0
    # Largest single order. Bigger rebalances are spread over later checks.
    max_order_usd: float = 2_500.0
    # Largest share of the budget any one symbol may take.
    max_position_pct: float = 0.15
    # Skip orders smaller than this, except full exits.
    min_order_usd: float = 100.0
    # "intraday": re-check every interval_minutes while the market is open.
    # "near_close": check once, close_check_minutes before the close (what the
    # backtest models).
    # near_close is the default: it is what every backtest and accuracy test
    # measured, and daily-bar signals flicker when re-checked through the day.
    schedule: str = "near_close"
    interval_minutes: int = 15
    close_check_minutes: int = 20
    # Wait this long after the open before the first trade of the day.
    open_delay_minutes: int = 5
    # No new orders in the last few minutes before the close.
    stop_before_close_minutes: int = 2
    # Don't reverse a symbol the bot traded within this many minutes, so
    # signals near a threshold can't make it flip back and forth.
    cooldown_minutes: int = 60
    # Limit orders at the live price +/- this collar; "market" sends market orders.
    order_type: str = "limit"
    limit_collar_bps: float = 10.0
    max_orders_per_day: int = 60
    # Retune strategies once a day after the close.
    auto_learn: bool = True
    # Start trading again automatically when the service restarts.
    resume_on_restart: bool = False
    # Position sizing (applied to RiskLimits; see apply_risk_controls).
    size_by_active: bool = True
    max_index_pct: float = 0.6
    regime_cut: float = 1.0

    LIMITS = {
        "capital_usd": (0.0, 10_000_000.0),
        "max_order_usd": (1.0, 10_000_000.0),
        "max_position_pct": (0.01, 1.0),
        "min_order_usd": (0.0, 1_000_000.0),
        "interval_minutes": (1, 390),
        "close_check_minutes": (3, 120),
        "open_delay_minutes": (0, 120),
        "stop_before_close_minutes": (0, 60),
        "cooldown_minutes": (0, 390),
        "limit_collar_bps": (1.0, 200.0),
        "max_orders_per_day": (1, 1000),
        "max_index_pct": (0.01, 1.0),
        "regime_cut": (0.0, 1.0),
    }
    CHOICES = {"mode": ("watch", "paper"), "schedule": ("intraday", "near_close"), "order_type": ("limit", "market")}

    @classmethod
    def from_dict(cls, data: dict | None) -> "LiveControls":
        out = cls()
        if data:
            out = out.updated(data, strict=False)
        return out

    def updated(self, changes: dict, strict: bool = True) -> "LiveControls":
        """A copy with ``changes`` applied and validated. Raises ValueError on
        bad input when ``strict``; otherwise drops bad or unknown fields."""
        from dataclasses import fields, replace

        names = {f.name for f in fields(self)}
        clean = {}
        for key, value in changes.items():
            try:
                if key not in names:
                    raise ValueError(f"unknown setting {key!r}")
                default = getattr(LiveControls, key)
                if isinstance(default, bool):
                    if not isinstance(value, bool):
                        raise ValueError(f"{key} must be true or false")
                elif isinstance(default, (int, float)):
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ValueError(f"{key} must be a number")
                    value = int(value) if isinstance(default, int) else float(value)
                    lo, hi = self.LIMITS[key]
                    if not lo <= value <= hi:
                        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
                elif key in self.CHOICES and value not in self.CHOICES[key]:
                    raise ValueError(f"{key} must be one of {', '.join(self.CHOICES[key])}")
                clean[key] = value
            except ValueError:
                if strict:
                    raise
        return replace(self, **clean)

    def to_dict(self) -> dict:
        from dataclasses import asdict

        return asdict(self)


def apply_risk_controls(risk: "RiskLimits", controls: "LiveControls | dict | None") -> "RiskLimits":
    """Copy the sizing settings chosen in the dashboard onto the risk limits,
    so live trading, backtests and accuracy tests size positions the same way."""
    if controls is None:
        return risk
    c = controls if isinstance(controls, LiveControls) else LiveControls.from_dict(controls)
    risk.size_by_active = c.size_by_active
    risk.max_index_position = c.max_index_pct
    risk.regime_cut = c.regime_cut
    return risk


def load_dotenv(path: str = ".env") -> list[str]:
    """Minimal .env reader: KEY=value lines. Variables already set win.
    Returns the names it set (never the values)."""
    if not os.path.exists(path):
        return []
    loaded = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) > 1:
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].split("\t#", 1)[0].strip()
            if value and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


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
