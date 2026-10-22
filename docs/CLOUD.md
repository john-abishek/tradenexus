# Running TradeNexus in the cloud

The same live service that runs on your PC (`npm start`) runs in a Docker
container on any host, so the bot keeps working when your computer is off.
You supervise it from the same dashboard in your browser, behind a password.

**Run only one bot per Alpaca account.** Stop the copy on your PC (and keep the
GitHub Actions schedule off) before the cloud copy starts trading, or two bots
will trade the same account.

## What the container needs

| Setting | Required | What it is |
|---|---|---|
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | yes | Your Alpaca **paper** keys |
| `TRADENEXUS_PASSWORD` | yes | Dashboard password, at least 12 characters. Use a long random one. The service refuses to start on a public address without it. |
| `TRADENEXUS_ALLOWED_HOSTS` | recommended | Your app's hostname, e.g. `tradenexus.fly.dev`. Requests for any other host are refused. |
| `TRADENEXUS_TOKEN` | optional | A long random token for tools, so `python -m tradenexus oversee` (or Claude) can read the bot's health from your PC. |
| `ANTHROPIC_API_KEY` (+ `ANTHROPIC_WORKSPACE_ID`) | optional | For the nightly AI review |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | optional | Keep the bot's memory in Supabase instead of on a disk |
| `TRADENEXUS_FEED` | optional | `iex` (free, default) or `sip` |

The bot's memory (settings, strategies, journal, backtests, accuracy tests,
recorded predictions, snapshots) lives in `/data`. Give the container a
persistent disk there, or it forgets everything on every restart. (With
Supabase, settings and the journal live in Supabase; reports and snapshots
still use `/data`.)

The host provides HTTPS. Session cookies are marked Secure, so sign in over
`https://`. `/healthz` answers without signing in, for the host's health checks.

In **Trade settings**, turn on *Resume trading automatically when the service
restarts*. Cloud hosts restart containers when you deploy or when they do
maintenance, and the bot always comes back stopped unless that's on.

Cost: a small always-on machine is about $2–7 a month on any of these hosts.
Free tiers that sleep when idle don't work for a trading bot.

## Fly.io

```bash
fly launch --no-deploy            # uses the Dockerfile; pick a region near New York (ewr)
fly volumes create tnx_data --size 1
```

Add this to `fly.toml`:

```toml
[mounts]
  source = "tnx_data"
  destination = "/data"

[http_service]
  internal_port = 8765
  force_https = true
  auto_stop_machines = "off"   # a trading bot must not sleep
  min_machines_running = 1
```

```bash
fly secrets set ALPACA_API_KEY=... ALPACA_SECRET_KEY=... TRADENEXUS_PASSWORD=... \
  TRADENEXUS_ALLOWED_HOSTS=<your-app>.fly.dev
fly deploy
```

## Railway

New project → Deploy from GitHub repo (it finds the Dockerfile). Add a volume
mounted at `/data`, add the variables above, and generate a domain under
Networking. Railway sets `PORT` itself.

## Render

New → Web Service → your repo, runtime Docker. Choose a paid instance (the free
one sleeps), add a persistent disk mounted at `/data`, add the environment
variables, and set the health check path to `/healthz`.

## A plain VPS

```bash
git clone https://github.com/johnabishekpeter-stack/tradenexus && cd tradenexus
cp .env.example .env               # fill in the settings above
mkdir data && sudo chown 10001 data
docker compose up -d --build
```

The compose file binds the port to localhost only. Put an HTTPS proxy in front,
for example Caddy with a one-line Caddyfile: `your.domain { reverse_proxy 127.0.0.1:8765 }`.

## Overseeing the cloud bot

From your PC:

```powershell
$env:TRADENEXUS_URL = "https://<your-app>"
$env:TRADENEXUS_TOKEN = "<the TRADENEXUS_TOKEN you set>"
python -m tradenexus oversee --watch
```

It prints the watchdog's health report and follows the activity log. It only
reads; it can't start, stop or change the bot.

## Updating

Push to GitHub and redeploy (`fly deploy`, or let Railway/Render redeploy on
push). The bot's memory on `/data` survives.
