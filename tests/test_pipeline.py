from tradenexus.backtest import run_backtest
from tradenexus.config import Settings
from tradenexus.engine import decide
from tradenexus.state import BotState, LocalStore


def test_decide_produces_targets_within_limits(bars):
    settings = Settings(universe=list(bars))
    d = decide(bars, BotState(), settings, equity=100_000)
    assert (d.targets >= 0).all()
    assert d.targets.sum() <= settings.risk.max_gross + 1e-9
    assert (d.targets <= settings.risk.max_position + 1e-9).all()


def test_decide_goes_to_cash_on_halt(bars):
    settings = Settings(universe=list(bars), halt=True)
    assert decide(bars, BotState(), settings, equity=100_000).targets.empty


def test_backtest_runs_and_reports(bars):
    result = run_backtest(bars, Settings(universe=list(bars)), start_after=300)
    m = result.metrics()
    assert result.equity.notna().all()
    assert -1 < m["bot_max_drawdown"] <= 0
    assert m["avg_exposure"] <= 1.0 + 1e-9


def test_local_store_roundtrip(tmp_path):
    store = LocalStore(str(tmp_path / "state.json"))
    state = store.load()
    state.params["trend"] = {"fast": 20, "slow": 100}
    state.peak_equity = 123.0
    store.save(state)
    store.journal("test", {"x": 1})
    loaded = store.load()
    assert loaded.params == state.params and loaded.peak_equity == 123.0
    assert (tmp_path / "journal.jsonl").exists()
