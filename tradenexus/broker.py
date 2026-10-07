"""Order planning and the Alpaca broker connection."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd


@dataclass
class Order:
    symbol: str
    side: str  # "buy" or "sell"
    qty: int
    reason: str = ""
    limit_price: float | None = None  # None means a market order


# Orders the live service places carry this prefix in their client order id,
# so it only ever cancels or counts its own orders, never manual ones.
BOT_PREFIX = "tnx-"


@dataclass
class Account:
    equity: float
    cash: float
    positions: dict[str, float]  # symbol -> shares


def plan_orders(
    targets: pd.Series,
    account: Account,
    prices: pd.Series,
    min_trade: float,
) -> list[Order]:
    """Orders that move the account from its current holdings to ``targets``
    (weights of equity). Sells come first so buys have the cash."""
    symbols = sorted(set(targets.index) | set(account.positions))
    orders: list[Order] = []
    for sym in symbols:
        price = float(prices.get(sym, float("nan")))
        if not math.isfinite(price) or price <= 0:
            continue
        held = account.positions.get(sym, 0.0)
        want = math.floor(float(targets.get(sym, 0.0)) * account.equity / price)
        delta = want - held
        if delta == 0:
            continue
        # Always allow a full exit; otherwise skip trades too small to matter.
        full_exit = want == 0 and held > 0
        if not full_exit and abs(delta) * price < min_trade * account.equity:
            continue
        side = "buy" if delta > 0 else "sell"
        qty = int(abs(delta))
        if qty > 0:
            orders.append(Order(sym, side, qty, "exit" if full_exit else "rebalance"))
    return sorted(orders, key=lambda o: o.side != "sell")


class AlpacaBroker:
    def __init__(self, key: str, secret: str, paper: bool = True):
        from alpaca.trading.client import TradingClient

        if not key or not secret:
            raise RuntimeError("Set ALPACA_API_KEY and ALPACA_SECRET_KEY (paper trading keys).")
        self.paper = paper
        self.client = TradingClient(key, secret, paper=paper)

    def market_open(self) -> bool:
        return bool(self.client.get_clock().is_open)

    def account(self) -> Account:
        acct = self.client.get_account()
        positions = {p.symbol: float(p.qty) for p in self.client.get_all_positions()}
        return Account(equity=float(acct.equity), cash=float(acct.cash), positions=positions)

    def cancel_open_orders(self) -> int:
        """Clear orders left over from an earlier run so they can't double up."""
        cancelled = self.client.cancel_orders()
        return len(cancelled or [])

    def submit(self, order: Order) -> str:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        req = MarketOrderRequest(
            symbol=order.symbol,
            qty=order.qty,
            side=OrderSide.BUY if order.side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
        )
        return str(self.client.submit_order(req).id)

    # ---- used by the live service ----

    def clock(self) -> dict:
        c = self.client.get_clock()
        return {"timestamp": c.timestamp, "is_open": bool(c.is_open), "next_open": c.next_open, "next_close": c.next_close}

    def account_info(self) -> dict:
        a = self.client.get_account()
        num = lambda v: float(v) if v is not None else None  # noqa: E731
        return {
            "equity": num(a.equity), "last_equity": num(a.last_equity), "cash": num(a.cash),
            "buying_power": num(a.buying_power), "status": str(getattr(a.status, "value", a.status)),
            "trading_blocked": bool(a.trading_blocked), "account_blocked": bool(a.account_blocked),
            "pattern_day_trader": bool(a.pattern_day_trader), "daytrade_count": a.daytrade_count,
        }

    def positions(self) -> list[dict]:
        num = lambda v: float(v) if v is not None else None  # noqa: E731
        return [
            {
                "symbol": p.symbol, "qty": num(p.qty), "avg_entry_price": num(p.avg_entry_price),
                "market_value": num(p.market_value), "cost_basis": num(p.cost_basis),
                "unrealized_pl": num(p.unrealized_pl), "unrealized_plpc": num(p.unrealized_plpc),
                "unrealized_intraday_pl": num(p.unrealized_intraday_pl),
                "current_price": num(p.current_price), "change_today": num(p.change_today),
            }
            for p in self.client.get_all_positions()
        ]

    def orders(self, after=None, open_only: bool = False) -> list[dict]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        req = GetOrdersRequest(status=QueryOrderStatus.OPEN if open_only else QueryOrderStatus.ALL,
                               after=after, limit=500)
        num = lambda v: float(v) if v is not None else None  # noqa: E731
        val = lambda v: str(getattr(v, "value", v)) if v is not None else None  # noqa: E731
        return [
            {
                "id": str(o.id), "client_order_id": o.client_order_id, "symbol": o.symbol, "side": val(o.side),
                "qty": num(o.qty), "filled_qty": num(o.filled_qty), "filled_avg_price": num(o.filled_avg_price),
                "type": val(o.order_type or o.type), "limit_price": num(o.limit_price), "status": val(o.status),
                "submitted_at": o.submitted_at, "filled_at": o.filled_at, "canceled_at": o.canceled_at,
            }
            for o in self.client.get_orders(filter=req)
        ]

    def cancel(self, order_id: str) -> None:
        self.client.cancel_order_by_id(order_id)

    def place(self, order: Order, client_order_id: str) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest

        common = dict(symbol=order.symbol, qty=order.qty, time_in_force=TimeInForce.DAY,
                      side=OrderSide.BUY if order.side == "buy" else OrderSide.SELL,
                      client_order_id=client_order_id)
        if order.limit_price is not None:
            req = LimitOrderRequest(limit_price=order.limit_price, **common)
        else:
            req = MarketOrderRequest(**common)
        o = self.client.submit_order(req)
        return {"id": str(o.id), "status": str(getattr(o.status, "value", o.status))}

    def close_position(self, symbol: str) -> None:
        self.client.close_position(symbol)

    def portfolio_history(self, days: int = 30) -> list[dict]:
        """End-of-day equity and profit/loss for the account, oldest first."""
        from datetime import datetime, timezone

        import pandas as pd
        from alpaca.trading.requests import GetPortfolioHistoryRequest

        period = "1M" if days <= 31 else "3M" if days <= 93 else "1A"
        h = self.client.get_portfolio_history(GetPortfolioHistoryRequest(period=period, timeframe="1D"))
        out = []
        for ts, eq, pl, plp in zip(h.timestamp or [], h.equity or [], h.profit_loss or [], h.profit_loss_pct or []):
            if eq is None:
                continue
            day = pd.Timestamp(datetime.fromtimestamp(ts, tz=timezone.utc)).tz_convert("America/New_York").date()
            out.append({"date": day.isoformat(), "equity": float(eq),
                        "profit_loss": float(pl) if pl is not None else None,
                        "profit_loss_pct": float(plp) if plp is not None else None})
        return out[-days:]
