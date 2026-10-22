"""Oversight from the command line: a health report from a running service.

    python -m tradenexus oversee            # one report from the local service
    python -m tradenexus oversee --watch    # follow events and health changes

For the local service it reads the token the service leaves for tools on this
PC. For a cloud service set TRADENEXUS_URL and TRADENEXUS_TOKEN (the same
TRADENEXUS_TOKEN configured on the server).

It only reads. It never starts, stops or changes the bot.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import requests

from .service import session_file

MARK = {"critical": "XX", "warning": "!!", "info": "--", "ok": "OK"}


def _connect(url: str | None) -> tuple[str, str]:
    if url or os.environ.get("TRADENEXUS_URL"):
        url = url or os.environ["TRADENEXUS_URL"]
        token = os.environ.get("TRADENEXUS_TOKEN", "")
        if not token:
            raise SystemExit("Set TRADENEXUS_TOKEN to the token configured on that service.")
        return url.rstrip("/"), token
    try:
        info = json.loads(session_file().read_text())
    except (OSError, json.JSONDecodeError):
        raise SystemExit("The local service isn't running (start it with: cd dashboard && npm start).") from None
    return info["url"], info["token"]


def _get(base: str, token: str, path: str):
    host = base.split("://", 1)[-1].split("/", 1)[0]
    r = requests.get(f"{base}/api/{path}", headers={"X-TNX-Token": token, "Host": host}, timeout=20)
    r.raise_for_status()
    return r.json()


def _ago(iso: str | None) -> str:
    if not iso:
        return "never"
    secs = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    return f"{int(secs)}s ago" if secs < 90 else f"{int(secs // 60)} min ago"


def _money(v) -> str:
    return "-" if v is None else f"${v:,.0f}"


def report(s: dict) -> str:
    t, m, a, h = s["trading"], s["market"], s.get("account") or {}, s["health"]
    mode = "stopped" if not t["running"] else ("watch only" if t["mode"] == "watch" else
                                              "PAPER trading" if s["service"]["paper"] else "LIVE trading")
    market = "open" if m.get("is_open") else "closed"
    lines = [f"TradeNexus: {mode} | market {market} | health {h['level'].upper()}"]
    for i in h["issues"]:
        lines.append(f"  {MARK[i['level']]} {i['message']}")
    eq, last = a.get("equity"), a.get("last_equity")
    day = f" ({eq - last:+,.0f} today)" if eq and last else ""
    lines.append(f"Account: equity {_money(eq)}{day} | bot invested {_money(s['bot']['invested'])} of "
                 f"{_money(s['bot']['budget'])} | cash {_money(a.get('cash'))}")
    d = s.get("decision") or {}
    th = d.get("throttle") or {}
    lines.append(f"Checks: last {_ago(t['last_check'])} | next {t['next_check'] or '-'} | failures {t['failures']}"
                 + (f" | exposure x{th['multiplier']:.2f}" if th else "")
                 + (f" ({'; '.join(th['reasons'])})" if th.get("reasons") else ""))
    held = [p for p in s["positions"] if p.get("managed") and p.get("qty")]
    if held:
        lines.append("Positions: " + ", ".join(
            f"{p['symbol']} {p['qty']:g} ({(p.get('unrealized_pl') or 0):+,.0f})" for p in held))
    bot = [o for o in s["orders"] if o.get("bot")]
    if bot:
        filled = sum(o["status"] == "filled" for o in bot)
        lines.append(f"Orders today: {len(bot)} from the bot ({filled} filled), "
                     f"{len(s['orders']) - len(bot)} manual")
    return "\n".join(lines)


def run(url: str | None = None, watch: bool = False, interval: float = 15) -> int:
    base, token = _connect(url)
    status = _get(base, token, "status")
    print(report(status), flush=True)
    events = _get(base, token, "events?after=0")["events"]
    if events:
        print("Recent events:")
        for e in events[-12:]:
            print(f"  {e['at'][11:19]}Z {e['level']:5} {e['message']}", flush=True)
    if not watch:
        return 0 if status["health"]["level"] != "critical" else 2
    last_id = events[-1]["id"] if events else 0
    level = status["health"]["level"]
    print(f"Watching every {interval:g}s (Ctrl+C to stop)...", flush=True)
    try:
        while True:
            time.sleep(interval)
            try:
                new = _get(base, token, f"events?after={last_id}")["events"]
                health = _get(base, token, "health")
            except requests.RequestException as exc:
                print(f"  XX service unreachable: {exc}", flush=True)
                continue
            for e in new:
                print(f"  {e['at'][11:19]}Z {e['level']:5} {e['message']}", flush=True)
                last_id = e["id"]
            if health["level"] != level:
                level = health["level"]
                print(f"  == health is now {level.upper()}: "
                      + "; ".join(i["message"] for i in health["issues"] if i["level"] != "info"), flush=True)
    except KeyboardInterrupt:
        return 0
