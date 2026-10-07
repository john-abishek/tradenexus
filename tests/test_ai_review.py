from datetime import date
from types import SimpleNamespace

from tradenexus.ai_review import Review, apply_review, run_review
from tradenexus.state import BotState


def _review(**kw):
    base = dict(risk_multiplier=1.0, pause_strategies=[], summary="ok", concerns=[], suggestions=[])
    return Review(**{**base, **kw})


def test_guardrails_clamp_and_ignore_unknown_strategies():
    state = BotState()
    changes = apply_review(state, _review(risk_multiplier=0.01, pause_strategies=["mean_reversion", "yolo"]), date(2026, 1, 5))
    assert state.ai_risk_multiplier == 0.25
    assert set(state.ai_paused) == {"mean_reversion"}
    assert any("mean_reversion" in c for c in changes)
    apply_review(state, _review(risk_multiplier=5.0), date(2026, 1, 6))
    assert state.ai_risk_multiplier == 1.0


def test_pauses_expire():
    state = BotState(ai_paused={"trend": "2026-01-01"})
    apply_review(state, _review(), date(2026, 1, 10))
    assert state.ai_paused == {}
    assert state.active_pauses("2026-01-10") == set()


class _FakeClient:
    def __init__(self, stop_reason, parsed=None):
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))
        self._resp = SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed)

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        return self._resp


def test_run_review_returns_parsed_output_and_handles_refusal():
    review = _review(summary="fine")
    client = _FakeClient("end_turn", review)
    assert run_review(client, "claude-opus-5-5", {"equity": 1}) is review
    call = client.calls[0]
    assert call["output_format"] is Review and call["fallbacks"] == "default"
    assert run_review(_FakeClient("refusal"), "claude-opus-5-5", {}) is None
