import http.client
import json
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

from tradenexus.config import Settings
from tradenexus.service import Api, Auth, make_handler
from tradenexus.state import LocalStore
from tradenexus.supervisor import Supervisor

TOKEN = "test-token"
PASSWORD = "correct horse battery"


def _start(tmp_path, auth_for_port):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    settings = Settings(state_path=str(tmp_path / "state.json"))  # no keys: no broker
    sup = Supervisor(settings, LocalStore(settings.state_path), data_dir=str(tmp_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Api(sup), auth_for_port(port)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port, sup


@pytest.fixture
def server(tmp_path):
    httpd, port, sup = _start(tmp_path, lambda port: Auth(
        local_token=TOKEN, allowed_hosts={f"localhost:{port}", f"127.0.0.1:{port}"}))
    yield port, sup
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def cloud(tmp_path):
    httpd, port, sup = _start(tmp_path, lambda port: Auth(password=PASSWORD, api_token="tool-token"))
    yield port, sup
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, token=TOKEN, host=None, ctype="application/json", cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": host or f"localhost:{port}"}
    if token:
        headers["X-TNX-Token"] = token
    if cookie:
        headers["Cookie"] = cookie
    data = None
    if body is not None:
        data = json.dumps(body) if ctype == "application/json" else body
        headers["Content-Type"] = ctype
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
    call.headers = dict(r.getheaders())
    try:
        return r.status, json.loads(raw)
    except json.JSONDecodeError:
        return r.status, raw.decode()


def test_api_needs_token(server):
    port, _ = server
    assert call(port, "GET", "/api/status", token=None)[0] == 401
    assert call(port, "GET", "/api/status", token="wrong")[0] == 401
    status, body = call(port, "GET", "/api/status")
    assert status == 200 and body["service"]["keys"] is False


def test_foreign_host_refused(server):
    port, _ = server
    assert call(port, "GET", "/api/status", host="evil.example")[0] == 403
    assert call(port, "GET", "/", host="evil.example")[0] == 403


def test_form_posts_refused(server):
    """A plain HTML form from another site can't send JSON with our header."""
    port, _ = server
    assert call(port, "POST", "/api/trading/start", body="mode=paper", ctype="text/plain")[0] == 415


def test_dashboard_page_gets_the_token(server):
    port, _ = server
    status, html = call(port, "GET", "/", token=None)
    assert status == 200 and f'content="{TOKEN}"' in html


def test_static_files_cannot_escape(server):
    port, _ = server
    assert call(port, "GET", "/../tradenexus/config.py", token=None)[0] == 404
    assert call(port, "GET", "/%2e%2e/pyproject.toml", token=None)[0] == 404


def test_controls_and_strategies_round_trip(server):
    port, sup = server
    status, body = call(port, "PUT", "/api/controls", {"capital_usd": 5000, "max_order_usd": 1000})
    assert status == 200 and body["capital_usd"] == 5000
    assert call(port, "PUT", "/api/controls", {"capital_usd": -5})[0] == 400
    status, body = call(port, "POST", "/api/strategies", {"type": "momentum", "label": "Slow momentum",
                                                          "params": {"lookback": 252}})
    assert status == 200 and body["id"] == "slow_momentum"
    status, info = call(port, "GET", "/api/strategies")
    assert "slow_momentum" in [s["id"] for s in info["strategies"]]
    assert {"macd", "bollinger", "momentum"} <= {c["type"] for c in info["catalog"]}
    assert call(port, "DELETE", "/api/strategies/slow_momentum")[0] == 200
    assert call(port, "DELETE", "/api/strategies/nope")[0] == 404


def test_trading_needs_keys(server):
    port, _ = server
    status, body = call(port, "POST", "/api/trading/start", {"mode": "paper"})
    assert status == 400 and "keys" in body["error"]


def test_healthz_needs_no_sign_in(cloud):
    port, _ = cloud
    assert call(port, "GET", "/healthz", token=None) == (200, {"ok": True})


def test_cloud_mode_requires_sign_in(cloud):
    port, _ = cloud
    status, _ = call(port, "GET", "/", token=None)
    assert status == 303 and call.headers["Location"] == "/login"
    assert call(port, "GET", "/api/status", token=None)[0] == 401
    assert call(port, "GET", "/api/status", token="guess")[0] == 401
    # Static assets load without signing in (they hold no secrets); data doesn't.
    assert call(port, "GET", "/app.js", token=None)[0] == 200


def test_cloud_sign_in_flow(cloud):
    port, _ = cloud
    status, page = call(port, "POST", "/login", body="password=wrong", ctype="application/x-www-form-urlencoded", token=None)
    assert status == 401 and "Wrong password" in page
    status, _ = call(port, "POST", "/login", body="password=" + PASSWORD.replace(" ", "+"),
                     ctype="application/x-www-form-urlencoded", token=None)
    assert status == 303
    cookie = call.headers["Set-Cookie"].split(";")[0]
    assert "HttpOnly" in call.headers["Set-Cookie"] and "SameSite=Strict" in call.headers["Set-Cookie"]
    status, html_page = call(port, "GET", "/", token=None, cookie=cookie)
    page_token = html_page.split('name="tnx-token" content="')[1].split('"')[0]
    assert status == 200 and page_token and 'content="password"' in html_page
    assert call(port, "GET", "/api/status", token=page_token, cookie=cookie)[0] == 200
    # The page token is useless without the session cookie, and vice versa.
    assert call(port, "GET", "/api/status", token=page_token)[0] == 401
    assert call(port, "GET", "/api/status", token=None, cookie=cookie)[0] == 401
    # Tools use the fixed API token.
    assert call(port, "GET", "/api/health", token="tool-token")[0] == 200
    call(port, "POST", "/logout", body="", ctype="application/x-www-form-urlencoded", token=None, cookie=cookie)
    assert call(port, "GET", "/api/status", token=page_token, cookie=cookie)[0] == 401


def test_cloud_sign_in_is_rate_limited(cloud):
    port, _ = cloud
    for _ in range(5):
        call(port, "POST", "/login", body="password=nope", ctype="application/x-www-form-urlencoded", token=None)
    status, page = call(port, "POST", "/login", body="password=" + PASSWORD.replace(" ", "+"),
                        ctype="application/x-www-form-urlencoded", token=None)
    assert status == 429 and "Too many attempts" in page


def test_public_bind_needs_password(monkeypatch):
    from tradenexus.service import serve

    monkeypatch.delenv("TRADENEXUS_PASSWORD", raising=False)
    with pytest.raises(SystemExit, match="TRADENEXUS_PASSWORD"):
        serve(None, port=0, open_browser=False, host="0.0.0.0")
    monkeypatch.setenv("TRADENEXUS_PASSWORD", "short")
    with pytest.raises(SystemExit, match="12 characters"):
        serve(None, port=0, open_browser=False, host="0.0.0.0")


def test_health_and_accuracy_endpoints(server):
    port, _ = server
    status, h = call(port, "GET", "/api/health")
    assert status == 200 and h["level"] == "critical" and h["issues"][0]["code"] == "no_keys"
    status, acc = call(port, "GET", "/api/accuracy")
    assert status == 200 and acc["report"] is None and acc["live"]["days_recorded"] == 0
    assert call(port, "POST", "/api/accuracy", {"folds": 9})[0] == 400


def test_second_copy_explains_the_port_is_taken(tmp_path, monkeypatch):
    from tradenexus.service import serve

    monkeypatch.delenv("TRADENEXUS_PASSWORD", raising=False)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    try:
        with pytest.raises(SystemExit, match="already running"):
            serve(None, port=port, open_browser=False)
    finally:
        sock.close()
