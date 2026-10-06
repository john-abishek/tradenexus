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
