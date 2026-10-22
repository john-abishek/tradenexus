import pytest

from tradenexus.learner import compute_signals
from tradenexus.strategies import (
    CATALOG, DEFAULT_TYPES, StrategySpec, build, coerce_params, default_specs, free_slot, load_plugins, new_id,
    specs_from_state,
)


def test_default_build_is_accurate_mode():
    assert [s.name for s in build()] == ["mean_reversion", "index_core"]


def test_presets_are_valid():
    from tradenexus.config import LiveControls
    from tradenexus.strategies import PRESETS

    assert set(PRESETS) == {"accurate", "original"}
    assert PRESETS["accurate"]["types"] == DEFAULT_TYPES
    for p in PRESETS.values():
        assert all(t in CATALOG for t in p["types"])
        LiveControls().updated(p["controls"])  # valid settings


def test_two_copies_of_one_type_keep_separate_records(bars):
    specs = [StrategySpec(id="trend", type="trend", slot=0),
             StrategySpec(id="trend_fast", type="trend", params={"fast": 10, "slow": 100}, slot=4)]
    strategies = build({"trend_fast": {"fast": 20}}, specs)
    names = [s.name for s in strategies]
    assert names.count("trend") == 1 and "trend_fast" in names
    fast = next(s for s in strategies if s.name == "trend_fast")
    assert fast.params == {"fast": 20, "slow": 100}  # tuned value layered on the user's settings
    signals = compute_signals({"SPY": bars["SPY"]}, strategies)
    assert set(signals) == set(names)


def test_disabled_strategies_are_left_out():
    specs = default_specs()
    specs[0].enabled = False
    assert "mean_reversion" not in [s.name for s in build(None, specs)]


def test_coerce_params():
    assert coerce_params(CATALOG["trend"], {"fast": 20.0}) == {"fast": 20}
    assert coerce_params(CATALOG["bollinger"], {"k": 2}) == {"k": 2.0}
    for bad in ({"fast": 20.5}, {"fast": "20"}, {"bogus": 1}, {"fast": 300, "slow": 100}, {"fast": True}):
        with pytest.raises(ValueError):
            coerce_params(CATALOG["trend"], bad)


def test_ids_and_slots():
    specs = default_specs()
    assert new_id(specs, "Mean reversion") == "mean_reversion_2"
    assert new_id(specs, "My MACD!") == "my_macd"
    assert new_id(specs, "123") == "s_123"
    assert free_slot(specs) == 2
    # Old saved state without slots gets distinct ones.
    loaded = specs_from_state([{"id": "a", "type": "trend"}, {"id": "b", "type": "macd"}, {"id": "c", "type": "gone"}])
    assert [s.id for s in loaded] == ["a", "b"] and len({s.slot for s in loaded}) == 2


def test_plugins(tmp_path):
    (tmp_path / "good.py").write_text(
        "import pandas as pd\n"
        "from tradenexus.strategies import Strategy\n"
        "class AlwaysIn(Strategy):\n"
        "    name = 'always_in'\n"
        "    description = 'Always invested.'\n"
        "    defaults = {'level': 1.0}\n"
        "    param_grid = {'level': [0.5, 1.0]}\n"
        "    def exposure(self, bars):\n"
        "        return pd.Series(self.params['level'], index=bars.index)\n"
    )
    (tmp_path / "broken.py").write_text("raise RuntimeError('boom')\n")
    (tmp_path / "clash.py").write_text(
        "from tradenexus.strategies import Strategy\n"
        "class T(Strategy):\n    name = 'trend'\n    defaults = {}\n    param_grid = {}\n"
    )
    (tmp_path / "_skipped.py").write_text("raise RuntimeError('should not load')\n")
    problems = load_plugins(str(tmp_path))
    try:
        assert "always_in" in CATALOG and CATALOG["always_in"].title == "Always in"
        assert any("broken.py" in p for p in problems)
        assert any("clash.py" in p and "built-in" in p for p in problems)
        assert not any("_skipped" in p for p in problems)
        assert CATALOG["trend"].__module__ == "tradenexus.strategies"
    finally:
        CATALOG.pop("always_in", None)


def test_template_strategy_is_causal(bars):
    import importlib.util
    import os

    import numpy as np
    import pandas as pd

    path = os.path.join(os.path.dirname(__file__), "..", "custom_strategies", "_template.py")
    spec = importlib.util.spec_from_file_location("template_strategy", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    strat = mod.RsiPullback()
    b = bars["QQQ"]
    expo = strat.exposure(b)
    assert expo.between(0, 1).all()
    shocked = b.copy()
    shocked.iloc[700:, :4] *= np.linspace(0.5, 2.0, len(b) - 700)[:, None]
    pd.testing.assert_series_equal(expo.iloc[:700], strat.exposure(shocked).iloc[:700])
    for params in mod.RsiPullback.grid():
        mod.RsiPullback(**params)
