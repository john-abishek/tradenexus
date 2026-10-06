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
| `tradenexus/strategies.py` | The four strategies |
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
