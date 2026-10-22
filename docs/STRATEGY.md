# Strategy plan

> **Update (Oct 2026): accurate mode is now the default.** A walk-forward test
> on three unseen years (each trained only on earlier data) showed the four
> strategies below picked no better than chance (their picks rose slightly
> less often than the same symbols did anyway, at the next-day, next-week and
> next-month horizons). Of the alternatives tested the same way, one held up:
> **mean reversion plus an index core** (always hold SPY; buy sharp dips in
> uptrending symbols around it), with the risk budget spread over the
> positions actually held and index funds allowed up to 60% of the budget.
> Its picks beat chance over the next week in 2 of 3 years (+1.9, −1.1 and
> +6.6 points over each symbol's own up-rate; rank IC 0.04). Next day: +1.4 on
> average, mostly from the latest year; roughly even at one month.
> Sharpe 1.48, worst drawdown 6.5%. (An earlier version of the test compared
> picks with the whole universe's up-rate, which credits simply holding SPY;
> the timing comparison fixes that.) It earned
> less than the original four in the 2023–26 bull market (+14% vs +19% a year),
> because it is selective. The original four remain available as a preset.
> Reproduce with `python -m tradenexus experiment` and `python -m tradenexus accuracy`.
>
> What didn't help on unseen data: a cross-sectional model (absolute or
> relative target), a 200-day market regime filter, Bollinger reversion,
> monthly momentum rotation (on the 20 symbols and on a 41-ETF universe),
> and a selective dip rotation on its own.

## What the bot trades

US stocks and ETFs on Alpaca, **long only** (it never shorts and never uses
leverage), once per trading day about 20 minutes before the close. The default
universe is 20 liquid names: the big index ETFs (SPY, QQQ, IWM, DIA), eight
sector ETFs, bonds (TLT), gold (GLD), and six mega-cap stocks. Bonds and gold
give it somewhere to go when stocks are falling.

Trading once a day keeps costs low, avoids the need for an always-on server,
and suits strategies that hold for days to months.

## The four strategies

| Strategy | Idea | Holds for | Does well when | Does badly when |
|---|---|---|---|---|
| **Trend following** | Own what is above its long moving average and whose fast average is above its slow one | Weeks to months | Markets trend (2020-21, 2023-24) | Markets chop sideways |
| **Mean reversion** | Buy a sharp 2-3 day dip in something that is still in a long-term uptrend; sell on the bounce | 2-10 days | Choppy, range-bound markets | A dip turns into a crash (it has a 5% stop below the 200-day average) |
| **Breakout** | Buy a close above the recent high; sell a close below the recent low | Weeks | New trends starting | False breakouts |
| **Learned model** | A logistic regression on nine price features (returns, RSI, distance from averages, volatility), retrained every month on the last two years, predicting whether the next week is up | Days to weeks | Whatever pattern has held recently | Regime changes it hasn't seen yet |

They are chosen because they tend to win at different times. Trend and
breakout make money in trending markets; mean reversion makes it in choppy
ones. A blend is steadier than any one of them.

## How it learns

1. **Every strategy always trades on paper inside the bot**, so each has a
   daily track record whether or not it currently gets money.
2. **Ensemble weighting (daily).** Capital is split across strategies by their
   risk-adjusted return over the last 63 trading days (a softmax over rolling
   Sharpe ratios). Strategies that are working get more; every active one keeps
   at least 5%.
3. **Benching (daily).** A strategy whose rolling Sharpe falls below -0.5 gets
   no capital. It keeps trading on paper and comes back automatically when its
   record recovers.
4. **Parameter retuning (nightly).** Each strategy tests every setting in a
   small grid (for example 10/20/50-day fast averages) on the last three years.
   A new setting replaces the current one only if it scores better on *both*
   the older stretch and the most recent six months, by a clear margin. That
   double check is what stops it from fitting noise.
5. **The learned model retrains itself** every 21 trading days on fresh data.

## How it corrects itself

| Trigger | Response |
|---|---|
| 10% below peak equity | All positions halved |
| 20% below peak equity | Everything sold; stays in cash until you review it and run `python -m tradenexus resume` |
| A day that loses more than 3% | Positions halved for the next session |
| A strategy losing persistently | Benched until it recovers (above) |
| Orders left over from a failed run | Cancelled before new ones are placed |
| Stale market data (no bar in 4 days) | Refuses to trade |
| One order rejected | Logged; the rest still go through |
| `TRADENEXUS_HALT=1` | Goes to cash on the next run |

Position sizes come from volatility: each holding gets an equal share of a 12%
annual volatility budget, so a jumpy stock gets a smaller position than a calm
ETF. No single symbol can exceed 15% of the account, and the total never
exceeds 100%. Trades smaller than 2% of the account are skipped to avoid churn.

## The AI review (Claude)

Every night, after retuning, Claude reads the bot's own report: equity and
drawdown, each strategy's weight, Sharpe and recent returns, current targets,
recent parameter changes, and the market backdrop (SPY, QQQ, TLT, GLD trend
and volatility). It returns a structured verdict: a summary, concerns,
suggestions for you, and two levers it may pull.

- **Lower risk**: a multiplier from 0.25 to 1.0 on all exposure.
- **Pause a strategy** for about a week.

Guardrails: it can only make the bot more cautious. It cannot raise risk above
the configured limits, change parameters, or place trades. If Claude is
unreachable or declines, the bot keeps running on its rules alone.

## Honest expectations

- Most simple strategies lose to buying and holding an index fund over long
  periods. This bot aims for steadier returns with smaller drawdowns, not to
  beat the market every year.
- The backtests in this repo so far run on **synthetic data**, which proves
  the machinery works, not that the strategies make money. The first real
  check is `python -m tradenexus backtest` with Alpaca keys, which replays
  six years of real prices.
- Plan to run in paper mode for at least two to three months, and compare it
  against simply holding SPY, before considering real money.
