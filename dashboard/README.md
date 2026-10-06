# TradeNexus dashboard

Plain HTML, CSS and JS with no npm dependencies, served by the bot's own
live service. Design source: https://www.figma.com/design/wT7Z13o3w6tK6D8KE6jQtU

```powershell
cd dashboard
npm start        # starts python -m tradenexus serve and opens http://localhost:8765
npm run data     # optional: write a static backtest to public/data.json
```

With the service running you get the Live, Strategies and Journal views and
can run backtests from the page. See the main README for what each control
does.

`npm start -- --port 9000` passes options through to the service.
