"""Web service: the dashboard plus a JSON API to supervise and control the bot.

    python -m tradenexus serve                       -> http://localhost:8765 (this PC only)
    TRADENEXUS_PASSWORD=... python -m tradenexus serve --host 0.0.0.0   (cloud)

On your own PC it binds to 127.0.0.1. Every API call needs the per-session
token embedded in the dashboard page, and requests whose Host header isn't
localhost are refused, so other websites open in your browser can't drive it.

In the cloud (any non-local address) a password is required: you sign in on a
login page, get an HttpOnly, SameSite=Strict session cookie, and the page gets
a per-session API token. Failed sign-ins are rate limited. ``/healthz`` answers
without signing in, for the host's health checks; it reveals nothing.
"""

from __future__ import annotations

import html
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .supervisor import Supervisor

STATIC = Path(os.environ.get("TRADENEXUS_STATIC") or Path(__file__).resolve().parent.parent / "dashboard" / "public")
TOKEN_META = '<meta name="tnx-token" content="">'
SESSION_HOURS = 12
PUBLIC_ASSETS = {".css", ".js", ".svg", ".ico", ".png", ".woff2"}


def _json_default(v):
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def session_file() -> Path:
    """Where the local service leaves its API token for tools on this PC
    (python -m tradenexus oversee). Outside the repo, so it isn't synced."""
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "tradenexus" / "session.json"


class Api:
    """Routes. Each handler returns (status, body)."""

    def __init__(self, sup: Supervisor):
        self.sup = sup
        s = sup
        self.routes = [
            ("GET", r"/api/status", lambda m, q, b: s.status()),
            ("GET", r"/api/health", lambda m, q, b: s.health()),
            ("GET", r"/api/events", lambda m, q, b: {"events": s.events_after(int(q.get("after", ["0"])[0] or 0))}),
            ("GET", r"/api/strategies", lambda m, q, b: s.strategies_info()),
            ("POST", r"/api/strategies", lambda m, q, b: s.add_strategy(b)),
            ("PATCH", r"/api/strategies/([a-z0-9_]+)", lambda m, q, b: s.update_strategy(m[1], b)),
            ("DELETE", r"/api/strategies/([a-z0-9_]+)", lambda m, q, b: s.remove_strategy(m[1]) or {"ok": True}),
            ("POST", r"/api/strategies/([a-z0-9_]+)/reset", lambda m, q, b: s.reset_strategy(m[1]) or {"ok": True}),
            ("POST", r"/api/presets/([a-z_]+)", lambda m, q, b: s.apply_preset(m[1])),
            ("PUT", r"/api/controls", lambda m, q, b: s.update_controls(b)),
            ("POST", r"/api/trading/start", lambda m, q, b: s.start_trading(b.get("mode", "watch")) or s.status()["trading"]),
            ("POST", r"/api/trading/stop", lambda m, q, b: {"cancelled": s.stop_trading()}),
            ("POST", r"/api/trading/check", lambda m, q, b: s.check_now() or {"ok": True}),
            ("POST", r"/api/halt", lambda m, q, b: s.set_halt(bool(b.get("on"))) or {"halted": s.state.halted}),
            ("POST", r"/api/close-all", lambda m, q, b: s.close_all()),
            ("POST", r"/api/learn", lambda m, q, b: s.learn_now() or {"ok": True}),
            ("POST", r"/api/backtest", lambda m, q, b: s.run_backtest(float(b.get("years", 6)), int(b.get("retune_every", 126))) or {"ok": True}),
            ("GET", r"/api/backtest", lambda m, q, b: s.backtest_info() or _fallback_backtest()),
            ("GET", r"/api/accuracy", lambda m, q, b: s.accuracy_info()),
            ("GET", r"/api/daily", lambda m, q, b: s.daily_stats(max(5, min(90, int(q.get("days", ["30"])[0]))))),
            ("POST", r"/api/accuracy", lambda m, q, b: s.run_accuracy(int(b.get("folds", 3)), float(b.get("months", 12))) or {"ok": True}),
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


class Auth:
    """Who may use the API. Local mode: one token, localhost only. Password
    mode: sign in for a session; each session gets its own API token."""

    def __init__(self, *, local_token: str | None = None, password: str | None = None,
                 api_token: str | None = None, allowed_hosts: set[str] | None = None, secure_cookies: bool = False):
        self.local_token = local_token
        self.password = password
        self.api_token = api_token  # optional fixed token for tools (TRADENEXUS_TOKEN)
        self.allowed_hosts = allowed_hosts
        self.secure_cookies = secure_cookies
        self.sessions: dict[str, tuple[str, float]] = {}  # cookie -> (api token, expires)
        self.failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @property
    def password_mode(self) -> bool:
        return bool(self.password)

    def host_ok(self, host: str | None) -> bool:
        return self.allowed_hosts is None or (host or "") in self.allowed_hosts

    def session(self, cookie_header: str | None) -> str | None:
        """The API token for a valid session cookie, else None."""
        sid = None
        for part in (cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tnx_session":
                sid = v
        if not sid:
            return None
        with self._lock:
            entry = self.sessions.get(sid)
            if not entry or entry[1] < time.time():
                self.sessions.pop(sid, None)
                return None
            return entry[0]

    def api_ok(self, token: str, cookie_header: str | None) -> bool:
        if not token:
            return False
        if self.api_token and secrets.compare_digest(token, self.api_token):
            return True
        if self.password_mode:
            expected = self.session(cookie_header)
            return bool(expected) and secrets.compare_digest(token, expected)
        return bool(self.local_token) and secrets.compare_digest(token, self.local_token)

    def blocked(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            recent = [t for t in self.failures.get(ip, []) if now - t < 600]
            self.failures[ip] = recent
            return len(recent) >= 5

    def login(self, ip: str, password: str) -> str | None:
        """New session cookie value on success; None (and a strike) on failure."""
        if self.blocked(ip):
            return None
        if not secrets.compare_digest(password.encode(), (self.password or "").encode()):
            with self._lock:
                self.failures.setdefault(ip, []).append(time.time())
            return None
        sid = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self.sessions = {k: v for k, v in self.sessions.items() if v[1] > now}
            self.sessions[sid] = (secrets.token_urlsafe(24), now + SESSION_HOURS * 3600)
        return sid

    def logout(self, cookie_header: str | None) -> None:
        for part in (cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tnx_session":
                with self._lock:
                    self.sessions.pop(v, None)

    def cookie(self, sid: str, max_age: int) -> str:
        attrs = f"tnx_session={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        return attrs + ("; Secure" if self.secure_cookies else "")


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TradeNexus · Sign in</title><link rel="icon" href="favicon.svg" type="image/svg+xml">
<link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px; font: 14px/1.4 Geist, system-ui, sans-serif; color: #16181b;
  background: radial-gradient(60vw 50vh at 10% 0%, #a8bbad, transparent 70%), radial-gradient(60vw 60vh at 100% 10%, #afbdd0, transparent 70%),
  radial-gradient(70vw 50vh at 40% 100%, #e5c7a3, transparent 70%), #e6e3dd; }
form { width: min(360px, 100%); padding: 28px; border-radius: 22px; background: rgba(255,255,255,.5); backdrop-filter: blur(40px);
  -webkit-backdrop-filter: blur(40px); box-shadow: 0 20px 50px -14px rgba(28,31,38,.15), inset 0 1px 0 rgba(255,255,255,.6); display: grid; gap: 14px; }
h1 { margin: 0; font-size: 18px; font-weight: 600; display: flex; align-items: center; gap: 10px; }
p { margin: 0; color: #4b4f56; font-size: 13px; }
input { height: 40px; padding: 0 12px; border-radius: 10px; border: 0; font: inherit; background: rgba(255,255,255,.85); box-shadow: inset 0 0 0 1px rgba(22,24,27,.12); }
input:focus { outline: 2px solid #16181b; }
button { height: 40px; border: 0; border-radius: 10px; background: #16181b; color: #fff; font: 500 14px Geist, system-ui, sans-serif; cursor: pointer; }
.err { color: #b42318; }
</style></head><body>
<form method="post" action="/login">
  <h1><svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true"><rect width="26" height="26" rx="8" fill="#16181B"/><path d="M6.5 16.5L10.5 12.2L13.6 14.8L19.5 8.8" stroke="#fff" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>TradeNexus</h1>
  <p>Sign in to supervise the bot.</p>
  __ERROR__
  <input type="password" name="password" placeholder="Password" autocomplete="current-password" required autofocus aria-label="Password">
  <button type="submit">Sign in</button>
</form></body></html>"""


def make_handler(api: Api, auth: Auth):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TradeNexus"

        def log_message(self, fmt, *args):  # keep the console for the bot's own messages
            pass

        def _client_ip(self) -> str:
            fwd = self.headers.get("X-Forwarded-For")
            return fwd.split(",")[0].strip() if fwd else self.client_address[0]

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data):
            self._send(status, json.dumps(data, default=_json_default).encode(), "application/json; charset=utf-8")

        def _redirect(self, to: str, cookie: str | None = None):
            extra = {"Location": to}
            if cookie:
                extra["Set-Cookie"] = cookie
            self._send(303, b"", "text/plain", extra)

        def _guard(self) -> bool:
            if not auth.host_ok(self.headers.get("Host")):
                self._json(403, {"error": "bad host"})
                return False
            return True

        def _api(self, method: str):
            # Always read the body first: replying while the client is still
            # sending makes some clients see a reset instead of the error.
            length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
            raw = self.rfile.read(length) if length > 0 else b""
            if not self._guard():
                return
            token = self.headers.get("X-TNX-Token", "")
            authz = self.headers.get("Authorization", "")
            if authz.startswith("Bearer "):
                token = authz[7:]
            if not auth.api_ok(token, self.headers.get("Cookie")):
                self._json(401, {"error": "not signed in or wrong session token; reload the dashboard"})
                return
            url = urlparse(self.path)
            body = {}
            if method in ("POST", "PUT", "PATCH"):
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    self._json(415, {"error": "send JSON"})
                    return
                try:
                    body = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    self._json(400, {"error": "invalid JSON"})
                    return
                if not isinstance(body, dict):
                    self._json(400, {"error": "send a JSON object"})
                    return
            status, out = api.dispatch(method, url.path, parse_qs(url.query), body)
            self._json(status, out)

        def _login_page(self, error: str = "", status: int = 200):
            msg = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
            self._send(status, LOGIN_PAGE.replace("__ERROR__", msg).encode(), "text/html; charset=utf-8")

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/healthz":
                return self._json(200, {"ok": True})
            if path.startswith("/api/"):
                return self._api("GET")
            if not self._guard():
                return
            if path == "/login" and auth.password_mode:
                return self._login_page()
            if path == "/":
                path = "/index.html"
            file = (STATIC / path.lstrip("/")).resolve()
            if STATIC.resolve() not in file.parents or not file.is_file():
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            page_token = auth.local_token
            if auth.password_mode and file.suffix not in PUBLIC_ASSETS:
                page_token = auth.session(self.headers.get("Cookie"))
                if not page_token:
                    return self._redirect("/login")
            body = file.read_bytes()
            if file.name == "index.html":
                body = body.replace(TOKEN_META.encode(), (
                    f'<meta name="tnx-token" content="{page_token}">'
                    f'<meta name="tnx-auth" content="{"password" if auth.password_mode else "local"}">').encode())
            ctype = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(200, body, ctype)

        def do_POST(self):
            path = urlparse(self.path).path
            if path in ("/login", "/logout") and auth.password_mode:
                if not self._guard():
                    return
                if path == "/logout":
                    auth.logout(self.headers.get("Cookie"))
                    return self._redirect("/login", auth.cookie("", 0))
                ip = self._client_ip()
                if auth.blocked(ip):
                    return self._login_page("Too many attempts. Try again in 10 minutes.", 429)
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
                sid = auth.login(ip, (form.get("password") or [""])[0])
                if not sid:
                    return self._login_page("Wrong password.", 401)
                return self._redirect("/", auth.cookie(sid, SESSION_HOURS * 3600))
            self._api("POST")

        def do_PUT(self):
            self._api("PUT")

        def do_PATCH(self):
            self._api("PATCH")

        def do_DELETE(self):
            self._api("DELETE")

    return Handler


def serve(sup: Supervisor, port: int = 8765, open_browser: bool = True, host: str = "127.0.0.1") -> None:
    mimetypes.add_type("text/javascript", ".js")
    local = host in ("127.0.0.1", "localhost", "::1")
    password = os.environ.get("TRADENEXUS_PASSWORD") or None
    if not local and not password:
        raise SystemExit("Refusing to listen on a public address without TRADENEXUS_PASSWORD. "
                         "Set a long random password (see docs/CLOUD.md).")
    if password and len(password) < 12:
        raise SystemExit("TRADENEXUS_PASSWORD must be at least 12 characters.")
    hosts = os.environ.get("TRADENEXUS_ALLOWED_HOSTS")
    allowed = ({h.strip() for h in hosts.split(",") if h.strip()} if hosts
               else ({f"localhost:{port}", f"127.0.0.1:{port}"} if local and not password else None))
    auth = Auth(local_token=None if password else (os.environ.get("TRADENEXUS_TOKEN") or secrets.token_urlsafe(24)),
                password=password, api_token=os.environ.get("TRADENEXUS_TOKEN") or None, allowed_hosts=allowed,
                secure_cookies=os.environ.get("TRADENEXUS_SECURE_COOKIES", "1" if not local else "0") == "1")
    try:
        server = ThreadingHTTPServer((host, port), make_handler(Api(sup), auth))
    except OSError as exc:
        raise SystemExit(f"Port {port} is already in use ({exc.strerror}). TradeNexus is probably already "
                         f"running: open http://localhost:{port}, or stop the other copy first.") from None
    sf = session_file()
    if local and auth.local_token:
        try:  # lets tools on this PC (python -m tradenexus oversee) talk to the service
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(json.dumps({"url": f"http://localhost:{port}", "token": auth.local_token, "pid": os.getpid()}))
        except OSError:
            pass
    sup.start()
    url = f"http://localhost:{port}" if local else f"http://{host}:{port}"
    print(f"TradeNexus is running: {url}  (Ctrl+C to stop)" + ("  [password sign-in]" if password else ""), flush=True)
    if open_browser and local:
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
        if local:
            try:
                sf.unlink()
            except OSError:
                pass
