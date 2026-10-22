"""Real-time prices and live order planning.

During market hours the strategies still think in daily bars. The live
service builds today's bar from Alpaca's real-time snapshot (open, high and
low so far, with the latest trade as the close) and appends it to the daily
history, so every check sees the market as it is right now.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from .broker import Order
from .config import LiveControls
from .data import Bars
from .risk import INDEX_FUNDS

# A quote older than this during market hours is treated as stale and its
# symbol is not traded.
STALE_AFTER = timedelta(minutes=15)


@dataclass
class Quote:
    symbol: str
    price: float  # latest trade
    at: str  # time of the latest trade (ISO, UTC)
    bid: float | None
    ask: float | None
    day: str | None  # New York date of the daily bar
    open: float | None
    high: float | None
    low: float | None
    volume: float | None
    prev_close: float | None

    def age(self, now: datetime) -> timedelta:
        return now - datetime.fromisoformat(self.at)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["change_pct"] = (self.price / self.prev_close - 1) if self.prev_close else None
        return d


def _ny_date(ts) -> str:
    return pd.Timestamp(ts).tz_convert("America/New_York").date().isoformat()


class AlpacaFeed:
    """Real-time snapshots from Alpaca's market data API. The free plan's real
    time feed is IEX; set TRADENEXUS_FEED=sip if your plan includes it."""

    def __init__(self, key: str, secret: str, feed: str = "iex"):
        from alpaca.data.enums import DataFeed
        from alpaca.data.historical import StockHistoricalDataClient

        self.client = StockHistoricalDataClient(key, secret)
        self.feed = DataFeed(feed)

    def snapshots(self, symbols: list[str]) -> dict[str, Quote]:
        from alpaca.data.requests import StockSnapshotRequest

        snaps = self.client.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=symbols, feed=self.feed))
        out = {}
        for sym, s in snaps.items():
            if s is None or s.latest_trade is None:
                continue
            day, prev, q = s.daily_bar, s.previous_daily_bar, s.latest_quote
            out[sym] = Quote(
                symbol=sym,
                price=float(s.latest_trade.price),
                at=pd.Timestamp(s.latest_trade.timestamp).tz_convert("UTC").isoformat(),
                bid=float(q.bid_price) if q and q.bid_price else None,
                ask=float(q.ask_price) if q and q.ask_price else None,
                day=_ny_date(day.timestamp) if day else None,
                open=float(day.open) if day else None,
                high=float(day.high) if day else None,
                low=float(day.low) if day else None,
                volume=float(day.volume) if day else None,
                prev_close=float(prev.close) if prev else None,
            )
        return out


def merge_live_bars(history: Bars, quotes: dict[str, Quote], today: date,
                    now: datetime | None = None) -> tuple[Bars, set[str]]:
    """Daily history plus a bar for ``today`` built from live quotes.

    Every symbol gets a row for today so they all line up. A symbol without a
    fresh quote gets a flat bar at its last close and is reported as stale;
    the caller must not trade it. Returns (bars, stale symbols).
    """
    now = now or datetime.now(timezone.utc)
    ts = pd.Timestamp(today)
    out: Bars = {}
    stale: set[str] = set()
    for sym, frame in history.items():
        frame = frame.loc[frame.index < ts]
        if frame.empty:
            stale.add(sym)
            continue
        q = quotes.get(sym)
        fresh = q is not None and q.day == today.isoformat() and q.age(now) <= STALE_AFTER
        if fresh:
            row = {"open": q.open or q.price, "high": max(q.high or q.price, q.price),
                   "low": min(q.low or q.price, q.price), "close": q.price, "volume": q.volume or 0.0}
        else:
            last = float(frame["close"].iloc[-1])
            row = {"open": last, "high": last, "low": last, "close": last, "volume": 0.0}
            stale.add(sym)
        out[sym] = pd.concat([frame, pd.DataFrame([row], index=[ts])])
    return out, stale


def limit_price(price: float, side: str, collar_bps: float) -> float:
    """Marketable limit: a little through the live price, rounded to the tick."""
    mult = 1 + collar_bps / 10_000 if side == "buy" else 1 - collar_bps / 10_000
    tick = 0.01 if price >= 1 else 0.0001
    raw = price * mult
    steps = math.ceil(raw / tick - 1e-9) if side == "buy" else math.floor(raw / tick + 1e-9)
    return round(steps * tick, 4 if tick < 0.01 else 2)


@dataclass
class Skip:
    symbol: str
    reason: str


def plan_live_orders(
    targets: pd.Series,
    positions: dict[str, float],
    prices: pd.Series,
    *,
    budget: float,
    controls: LiveControls,
    universe: list[str],
    cash: float,
    stale: set[str] = frozenset(),
    recent_trades: dict[str, tuple[str, datetime]] | None = None,
    now: datetime | None = None,
    force_exits: bool = False,
) -> tuple[list[Order], list[Skip]]:
    """Orders that move the bot's holdings toward ``targets`` (weights of
    ``budget``). Only symbols in ``universe`` are touched, so anything else in
    the account is left alone. Each order is capped at ``max_order_usd``;
    whatever is left is picked up by later checks.

    ``recent_trades`` maps symbol -> (side, time) of the bot's last trade; an
    order in the opposite direction inside the cooldown is skipped unless
    ``force_exits`` (risk exits always go through).
    """
    now = now or datetime.now(timezone.utc)
    recent_trades = recent_trades or {}
    collar = controls.limit_collar_bps if controls.order_type == "limit" else None
    managed = set(universe)
    symbols = sorted((set(targets.index) | {s for s, q in positions.items() if q}) & managed)
    sells: list[Order] = []
    buys: list[Order] = []
    skipped: list[Skip] = []
    for sym in symbols:
        price = float(prices.get(sym, float("nan")))
        held = float(positions.get(sym, 0.0))
        cap = max(controls.max_position_pct, controls.max_index_pct) if sym in INDEX_FUNDS else controls.max_position_pct
        weight = min(float(targets.get(sym, 0.0)), cap)
        if not math.isfinite(price) or price <= 0:
            skipped.append(Skip(sym, "no price"))
            continue
        want = math.floor(weight * budget / price)
        delta = want - held
        if abs(delta) < 1:
            continue
        side = "buy" if delta > 0 else "sell"
        full_exit = want == 0 and held > 0
        if sym in stale:
            skipped.append(Skip(sym, "no fresh quote"))
            continue
        if not full_exit and abs(delta) * price < controls.min_order_usd:
            continue
        last = recent_trades.get(sym)
        if (last and last[0] != side and not force_exits
                and now - last[1] < timedelta(minutes=controls.cooldown_minutes)):
            skipped.append(Skip(sym, f"cooldown after a {last[0]} {int((now - last[1]).total_seconds() // 60)} min ago"))
            continue
        max_qty = math.floor(controls.max_order_usd / price)
        if max_qty < 1:
            skipped.append(Skip(sym, f"one share (${price:,.2f}) is above the max order size"))
            continue
        qty = int(min(abs(delta), max_qty))
        reason = "exit" if full_exit and qty == abs(delta) else ("rebalance" if held else "entry")
        if qty < abs(delta):
            reason += f" (part {qty} of {int(abs(delta))})"
        lp = limit_price(price, side, collar) if collar else None
        (sells if side == "sell" else buys).append(Order(sym, side, qty, reason, lp))

    # Buys must fit in cash plus what the sells will free up.
    available = max(0.0, cash) + sum(o.qty * float(prices[o.symbol]) for o in sells)
    affordable: list[Order] = []
    for o in sorted(buys, key=lambda o: -o.qty * float(prices[o.symbol])):
        px = o.limit_price or float(prices[o.symbol])
        cost = o.qty * px
        if cost <= available:
            affordable.append(o)
            available -= cost
            continue
        qty = math.floor(available / px)
        if qty >= 1 and qty * px >= controls.min_order_usd:
            affordable.append(Order(o.symbol, o.side, qty, o.reason + " (cash-limited)", o.limit_price))
            available -= qty * px
        else:
            skipped.append(Skip(o.symbol, "not enough cash"))
    return sells + sorted(affordable, key=lambda o: o.symbol), skipped
