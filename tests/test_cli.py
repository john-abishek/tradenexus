import json

import tradenexus.broker as broker_mod
import tradenexus.cli as cli
from tradenexus.broker import Account
from tradenexus.data import synthetic_bars


class FakeBroker:
    submitted = []

    def __init__(self, key, secret, paper=True):
        assert paper, "tests must never unlock live trading"

    def market_open(self):
        return True

    def cancel_open_orders(self):
        return 0

    def account(self):
        return Account(equity=100_000, cash=100_000, positions={})

    def submit(self, order):
        FakeBroker.submitted.append(order)
        return f"id-{len(FakeBroker.submitted)}"


def _setup(monkeypatch, tmp_path):
    bars = synthetic_bars(["SPY", "QQQ", "TLT", "GLD"], days=700, seed=5)
    # Pretend the synthetic history ends today so the freshness check passes.
    import pandas as pd

    shift = pd.Timestamp.today().normalize() - bars["SPY"].index[-1]
    bars = {s: b.set_axis(b.index + shift) for s, b in bars.items()}
    monkeypatch.setattr(cli, "_load_bars", lambda settings, years=4.0: bars)
    monkeypatch.setattr(broker_mod, "AlpacaBroker", FakeBroker)
    monkeypatch.setenv("TRADENEXUS_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("TRADENEXUS_UNIVERSE", "SPY,QQQ,TLT,GLD")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("TRADENEXUS_LIVE_TRADING", raising=False)


def test_trade_submits_orders_and_saves_state(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    FakeBroker.submitted = []
    assert cli.main(["trade"]) == 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["peak_equity"] == 100_000
    assert all(o.side == "buy" for o in FakeBroker.submitted)


def test_dry_run_sends_nothing(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    FakeBroker.submitted = []
    assert cli.main(["trade", "--dry-run"]) == 0
    assert FakeBroker.submitted == []
    assert not (tmp_path / "state.json").exists()


def test_learn_without_ai(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    assert cli.main(["learn", "--no-ai"]) == 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["last_tune"]


def test_live_trading_needs_exact_phrase(monkeypatch):
    from tradenexus.config import LIVE_UNLOCK_PHRASE, Settings

    monkeypatch.setenv("TRADENEXUS_LIVE_TRADING", "yes")
    assert Settings.from_env().paper
    monkeypatch.setenv("TRADENEXUS_LIVE_TRADING", LIVE_UNLOCK_PHRASE)
    assert not Settings.from_env().paper


def test_resume_resets_peak(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    (tmp_path / "state.json").write_text(json.dumps({"peak_equity": 100.0, "last_equity": 75.0}))
    assert cli.main(["resume"]) == 0
    assert json.loads((tmp_path / "state.json").read_text())["peak_equity"] == 75.0


def test_watch_records_predictions_and_never_touches_orders(monkeypatch, tmp_path):
    import tradenexus.live as live_mod

    _setup(monkeypatch, tmp_path)
    FakeBroker.submitted = []
    cancelled = []
    monkeypatch.setattr(FakeBroker, "cancel_open_orders", lambda self: cancelled.append(1) or 0, raising=False)

    class NoFeed:
        def __init__(self, *a, **k):
            pass

        def snapshots(self, symbols):
            return {}

    monkeypatch.setattr(live_mod, "AlpacaFeed", NoFeed)
    preds = tmp_path / "predictions.json"
    out = tmp_path / "watch.json"
    assert cli.main(["watch", "--predictions", str(preds), "--out", str(out)]) == 0
    assert FakeBroker.submitted == [] and cancelled == []
    days = json.loads(preds.read_text())
    assert len(days) == 1 and next(iter(days.values()))["mode"] == "watch"
    report = json.loads(out.read_text())
    assert report["mode"] == "watch"
    journal = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert journal[-1]["kind"] == "watch"


def test_watch_keeps_predictions_in_a_shared_store(monkeypatch, tmp_path):
    import pandas as pd

    import tradenexus.live as live_mod
    from tradenexus.state import BotState

    _setup(monkeypatch, tmp_path)

    class NoFeed:
        def __init__(self, *a, **k):
            pass

        def snapshots(self, symbols):
            return {}

    class CloudStore:  # stands in for Supabase: nothing survives on disk
        docs = {"predictions": {"2020-01-02": {"at": "x", "mode": "watch", "symbols": {}}}}
        journaled = []

        def load(self):
            return BotState()

        def save(self, state):
            pass

        def journal(self, kind, payload):
            self.journaled.append(kind)

        def load_doc(self, name):
            return self.docs.get(name)

        def save_doc(self, name, data):
            self.docs[name] = json.loads(json.dumps(data))

    monkeypatch.setattr(live_mod, "AlpacaFeed", NoFeed)
    monkeypatch.setattr(cli, "open_store", lambda settings: CloudStore())
    preds = tmp_path / "fresh" / "predictions.json"
    assert cli.main(["watch", "--once", "--predictions", str(preds)]) == 0
    days = CloudStore.docs["predictions"]
    assert "2020-01-02" in days and len(days) == 2  # earlier days kept, today added
    assert CloudStore.journaled == ["watch"]

    # A second scheduled run the same day does nothing.
    today = pd.Timestamp.now(tz="America/New_York").date().isoformat()
    days[today] = days.pop(max(k for k in days if k != "2020-01-02"))
    assert cli.main(["watch", "--once", "--predictions", str(preds)]) == 0
    assert CloudStore.journaled == ["watch"]
