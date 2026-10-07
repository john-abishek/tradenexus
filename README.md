# TradeNexus

A self-learning, self-correcting trading bot for US stocks and ETFs on
[Alpaca](https://alpaca.markets). It runs in **paper trading** (simulated
money) by default.

Four strategies (trend following, mean reversion, breakout, and a
self-retraining model) trade side by side. The bot moves money toward
whichever are working, benches the ones that aren't, retunes their settings
every night, and has Claude review each day and dial risk down when something
looks off. Circuit breakers cut exposure on drawdowns and bad days.

See [docs/STRATEGY.md](docs/STRATEGY.md) for the full strategy plan.

```
bars -> 4 strategies -> track records -> ensemble weights -> volatility sizing
     -> risk throttle (drawdown, daily loss, AI review) -> orders on Alpaca
```

## Quick start

```bash
pip install -e ".[dev]"
cp .env.example .env              # fill in your Alpaca paper keys
set -a; . ./.env; set +a

pytest -q                         # run the tests
python -m tradenexus backtest     # replay ~6 years of real prices (needs Alpaca keys)
python -m tradenexus backtest --synthetic   # no keys needed
python -m tradenexus trade --dry-run --force   # see what it would buy today
python -m tradenexus trade        # place today's orders (paper account)
python -m tradenexus learn        # retune + AI review (run after the close)
python -m tradenexus status       # what the bot remembers
python -m tradenexus resume       # restart after a 20% drawdown halt
```

## The live service and dashboard

```powershell
cd dashboard
npm start            # or: python -m tradenexus serve   -> http://localhost:8765
```

The service runs on your machine and keeps running until you stop it (Ctrl+C).
It reads `.env` itself. Trading is always **stopped** when it starts.

- **Real-time prices.** It polls Alpaca's real-time snapshots (the free IEX
  feed by default; set `TRADENEXUS_FEED=sip` if your plan includes SIP). While
  the market is open, today's bar is built from live prices, so every check
  sees the market as it is right now.
- **Watch only or paper trading.** *Watch only* runs every check and logs the
  orders it would place without sending them. *Start paper trading* sends
  them to your Alpaca paper account. Live money still needs the unlock phrase
  in the environment; the dashboard can't switch it on.
- **How much it trades** (Trade settings): a budget (the most it may have
  invested), a maximum per order (bigger changes are split across checks), a
  maximum per symbol, a minimum order, and a cap on orders per day. Orders are
  marketable limit orders a few basis points through the live price by default.
- **When it trades**: every N minutes through the day, or once near the close
  (what the backtest models). It waits a few minutes after the open, stops
  just before the close, and won't reverse a symbol it traded within the
  cooldown.
- **Supervision**: live account, positions, prices, the bot's target for each
  symbol, strategy weights, every order and fill, and a running activity log.
  *Halt* sends it to cash at the next check. *Close all positions* stops it and
  sells everything in its universe. It never touches symbols outside its
  universe or cancels orders it didn't place, and three failed checks in a row
  stop trading.
- **Learning**: *Learn now* retunes every strategy. With auto-learn on, that
  also happens after every close, followed by the AI review if
  `ANTHROPIC_API_KEY` is set.
- **Revert**: back to the factory strategies and settings. A snapshot is saved
  first, so *Restore a snapshot* undoes it.
- **Strategies**: switch any strategy on or off, change its settings, add more
  from the catalog (trend, mean reversion, breakout, learned model, MACD trend,
  Bollinger reversion, momentum; up to 8 at once), or write your own in
  `custom_strategies/` (see `_template.py`). *Backtest this set* replays
  history with exactly the strategies you've configured.

The API binds to 127.0.0.1 and needs a per-session token that only the
dashboard page carries, so other websites can't drive it. Keep the PC awake
and the service running during market hours; if it stops, nothing trades.
Don't run the GitHub Actions schedule at the same time, or two bots will trade
one account.

## Backtesting on GitHub

Add the repository secrets `ALPACA_API_KEY` and `ALPACA_SECRET_KEY` (your
paper keys), then run the **Backtest** workflow from the Actions tab. The
results appear on the run's summary page, and the equity curve is attached as
a download. It never places orders.

## Running it on a schedule

`.github/workflows/trade.yml` runs `trade` at 3:40pm New York time on weekdays
and `learn` overnight. It is off until you:

1. Run `supabase/migrations/0001_bot_state.sql` in a Supabase project (so state
   survives between runs).
2. Add repository secrets `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`,
   `ANTHROPIC_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`.
3. Set the repository variable `TRADING_ENABLED` to `true`.

Set the variable `TRADENEXUS_HALT` to `1` to send the bot to cash on its next
run.

## Safety

- Paper trading unless `TRADENEXUS_LIVE_TRADING` is set to the exact phrase in
  `tradenexus/config.py`. Don't set it until paper results justify it.
- Long only, no leverage, max 15% per symbol.
- The AI review can only reduce risk; it never places trades or raises limits.

## Layout

| File | What it does |
|---|---|
| `tradenexus/strategies.py` | Strategy catalog, configured strategies, custom plugins |
| `tradenexus/live.py` | Real-time prices, today's live bar, live order sizing |
| `tradenexus/supervisor.py` | The live loop: schedule, checks, orders, learning, revert |
| `tradenexus/service.py` | Local web server: dashboard + control API |
| `dashboard/` | The dashboard (`npm start`) |
| `custom_strategies/` | Your own strategies (copy `_template.py`) |
| `tradenexus/learner.py` | Strategy track records, ensemble weights, benching |
| `tradenexus/tuner.py` | Nightly walk-forward parameter retuning |
| `tradenexus/risk.py` | Volatility sizing and circuit breakers |
| `tradenexus/ai_review.py` | Claude's nightly review and its guardrails |
| `tradenexus/engine.py` | The decision pipeline shared by live and backtest |
| `tradenexus/broker.py` | Order planning and the Alpaca connection |
| `tradenexus/backtest.py` | Backtester using the same pipeline |
| `tradenexus/state.py` | Memory between runs (local file or Supabase) |
| `tradenexus/cli.py` | Commands |

Not financial advice. Trading involves risk of loss.
