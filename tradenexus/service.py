"""Local web service: the dashboard plus a JSON API to supervise and control
the bot.

    python -m tradenexus serve            -> http://localhost:8765

It binds to 127.0.0.1 only. Every API call needs the per-session token that
is embedded in the dashboard page, and requests whose Host header isn't
localhost are refused, so other websites open in your browser can't drive it.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .supervisor import Supervisor

STATIC = Path(__file__).resolve().parent.parent / "dashboard" / "public"
TOKEN_META = '<meta name="tnx-token" content="">'


def _json_default(v):
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


class Api:
    """Routes. Each handler returns (status, body)."""

    def __init__(self, sup: Supervisor):
        self.sup = sup
        s = sup
        self.routes = [
            ("GET", r"/api/status", lambda m, q, b: s.status()),
            ("GET", r"/api/events", lambda m, q, b: {"events": s.events_after(int(q.get("after", ["0"])[0] or 0))}),
            ("GET", r"/api/strategies", lambda m, q, b: s.strategies_info()),
            ("POST", r"/api/strategies", lambda m, q, b: s.add_strategy(b)),
            ("PATCH", r"/api/strategies/([a-z0-9_]+)", lambda m, q, b: s.update_strategy(m[1], b)),
            ("DELETE", r"/api/strategies/([a-z0-9_]+)", lambda m, q, b: s.remove_strategy(m[1]) or {"ok": True}),
            ("POST", r"/api/strategies/([a-z0-9_]+)/reset", lambda m, q, b: s.reset_strategy(m[1]) or {"ok": True}),
            ("PUT", r"/api/controls", lambda m, q, b: s.update_controls(b)),
            ("POST", r"/api/trading/start", lambda m, q, b: s.start_trading(b.get("mode", "watch")) or s.status()["trading"]),
            ("POST", r"/api/trading/stop", lambda m, q, b: {"cancelled": s.stop_trading()}),
            ("POST", r"/api/trading/check", lambda m, q, b: s.check_now() or {"ok": True}),
            ("POST", r"/api/halt", lambda m, q, b: s.set_halt(bool(b.get("on"))) or {"halted": s.state.halted}),
            ("POST", r"/api/close-all", lambda m, q, b: s.close_all()),
            ("POST", r"/api/learn", lambda m, q, b: s.learn_now() or {"ok": True}),
            ("POST", r"/api/backtest", lambda m, q, b: s.run_backtest(float(b.get("years", 6)), int(b.get("retune_every", 126))) or {"ok": True}),
            ("GET", r"/api/backtest", lambda m, q, b: s.backtest or _fallback_backtest()),
            ("POST", r"/api/revert", lambda m, q, b: s.revert(**{k: bool(b[k]) for k in ("strategies", "learning", "controls", "peak") if k in b})),
            ("GET", r"/api/snapshots", lambda m, q, b: {"snapshots": s.list_snapshots()}),
            ("POST", r"/api/snapshots/([\w.-]+)/restore", lambda m, q, b: s.restore_snapshot(m[1]) or {"ok": True}),
            ("GET", r"/api/journal", lambda m, q, b: {"entries": s.journal(min(500, int(q.get("limit", ["100"])[0])))}),
        ]

    def dispatch(self, method: str, path: str, query: dict, body: dict):
        for verb, pattern, fn in self.routes:
            m = re.fullmatch(pattern, path)
            if m and verb == method:
                try:
                    out = fn(m, query, body)
                    if out is None:
                        return 404, {"error": "not found"}
                    return 200, out
                except KeyError as exc:
                    return 404, {"error": f"not found: {exc}"}
                except ValueError as exc:
                    return 400, {"error": str(exc)}
                except Exception as exc:  # report, don't crash the server
                    return 500, {"error": str(exc)}
        return 404, {"error": "no such endpoint"}


def _fallback_backtest():
    path = STATIC / "data.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def make_handler(api: Api, token: str, port: int):
    allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "TradeNexus"

        def log_message(self, fmt, *args):  # keep the console for the bot's own messages
            pass

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data):
            self._send(status, json.dumps(data, default=_json_default).encode(), "application/json; charset=utf-8")

        def _guard(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                self._json(403, {"error": "bad host"})
                return False
            return True

        def _api(self, method: str):
            if not self._guard():
                return
            if not secrets.compare_digest(self.headers.get("X-TNX-Token", ""), token):
                self._json(401, {"error": "missing or wrong session token; reload the dashboard"})
                return
            url = urlparse(self.path)
            body = {}
            if method in ("POST", "PUT", "PATCH"):
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    self._json(415, {"error": "send JSON"})
                    return
                length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._json(400, {"error": "invalid JSON"})
                    return
                if not isinstance(body, dict):
                    self._json(400, {"error": "send a JSON object"})
                    return
            status, out = api.dispatch(method, url.path, parse_qs(url.query), body)
            self._json(status, out)

        def do_GET(self):
            if self.path.startswith("/api/"):
                return self._api("GET")
            if not self._guard():
                return
            path = urlparse(self.path).path
            if path == "/":
                path = "/index.html"
            file = (STATIC / path.lstrip("/")).resolve()
            if STATIC.resolve() not in file.parents or not file.is_file():
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            body = file.read_bytes()
            if file.name == "index.html":
                body = body.replace(TOKEN_META.encode(), f'<meta name="tnx-token" content="{token}">'.encode())
            ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(200, body, ctype, {"X-Frame-Options": "DENY"})

        def do_POST(self):
            self._api("POST")

        def do_PUT(self):
            self._api("PUT")

        def do_PATCH(self):
            self._api("PATCH")

        def do_DELETE(self):
            self._api("DELETE")

    return Handler


def serve(sup: Supervisor, port: int = 8765, open_browser: bool = True) -> None:
    mimetypes.add_type("text/javascript", ".js")
    token = os.environ.get("TRADENEXUS_TOKEN") or secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Api(sup), token, port))
    sup.start()
    url = f"http://localhost:{port}"
    print(f"TradeNexus is running: {url}  (Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping...")
    finally:
        if sup.running:
            sup.stop_trading("service shut down")
        sup.shutdown()
        server.server_close()
