import http.client
import json
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

from tradenexus.config import Settings
from tradenexus.service import Api, make_handler
from tradenexus.state import LocalStore
from tradenexus.supervisor import Supervisor

TOKEN = "test-token"


@pytest.fixture
def server(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    settings = Settings(state_path=str(tmp_path / "state.json"))  # no keys: no broker
    sup = Supervisor(settings, LocalStore(settings.state_path), data_dir=str(tmp_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Api(sup), TOKEN, port))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield port, sup
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, token=TOKEN, host=None, ctype="application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": host or f"localhost:{port}"}
    if token:
        headers["X-TNX-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body) if ctype == "application/json" else body
        headers["Content-Type"] = ctype
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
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
