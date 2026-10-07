"""Daily AI review with Claude.

After each session Claude reads the bot's own numbers (equity, drawdown,
each strategy's record and weight, the market backdrop, recent orders) and
returns a structured verdict. Guardrails keep the AI on the safe side: it can
lower risk or pause a strategy for a few days, but it can never raise risk
above the configured limits, change parameters, or place trades itself.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from pydantic import BaseModel, Field

from .state import BotState

MIN_AI_MULTIPLIER = 0.25
PAUSE_DAYS = 7  # calendar days

SYSTEM_PROMPT = """You are the risk reviewer for an automated, long-only US stock and ETF \
trading bot that trades a paper (simulated) Alpaca account once a day near the close.

The bot runs several strategies, listed with their records in the report (the \
default set is mean reversion, which buys sharp dips in uptrending symbols, plus \
an index core that always holds SPY). An ensemble weights them by recent risk-adjusted \
returns and benches any whose rolling Sharpe falls below a floor. Fixed circuit \
breakers already halve exposure at a 10% drawdown, go to cash at 20%, and halve \
exposure after a 3% daily loss.

Your job is the judgement those rules can't make: spot when recent behaviour looks \
broken or the market backdrop makes the current positioning unwise, and say so. \
You can only make the bot more cautious:
- risk_multiplier between 0.25 and 1.0 scales all exposure for the next session. \
Use 1.0 unless there is a concrete reason; the mechanical rules already handle \
ordinary drawdowns, so don't double-penalise them.
- pause_strategies lists strategies to sit out for about a week. Only pause one \
whose recent record or behaviour looks genuinely broken (for example, trading far \
more than usual or losing in a way its logic shouldn't).

Be specific and grounded in the numbers you are given. Do not invent data."""


class Review(BaseModel):
    risk_multiplier: float = Field(description="0.25 to 1.0; 1.0 means no change")
    pause_strategies: list[str] = Field(description="Strategy names to pause for about a week")
    summary: str = Field(description="Two or three sentences on how the bot is doing")
    concerns: list[str] = Field(description="Specific risks or anomalies noticed")
    suggestions: list[str] = Field(description="Ideas for the humans running the bot; not applied automatically")


def make_client():
    """Anthropic client from ANTHROPIC_API_KEY. Keys that aren't scoped to a
    workspace also need ANTHROPIC_WORKSPACE_ID."""
    import os

    import anthropic

    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID")
    return anthropic.Anthropic(default_headers={"anthropic-workspace-id": workspace} if workspace else None)


def run_review(client, model: str, report: dict) -> Review | None:
    """Ask Claude for a review. Returns None if the request was declined."""
    response = client.beta.messages.parse(
        model=model,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": "Today's report:\n\n" + json.dumps(report, indent=2, default=str)}],
        output_format=Review,
        output_config={"effort": "high"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        return None
    return response.parsed_output


def apply_review(state: BotState, review: Review, today: date) -> list[str]:
    """Fold the review into state within the guardrails. Returns what changed."""
    changes = []
    known = {s.id for s in state.strategy_specs()}
    mult = min(1.0, max(MIN_AI_MULTIPLIER, float(review.risk_multiplier)))
    if mult != state.ai_risk_multiplier:
        changes.append(f"risk multiplier {state.ai_risk_multiplier:.2f} -> {mult:.2f}")
    state.ai_risk_multiplier = mult
    until = (today + timedelta(days=PAUSE_DAYS)).isoformat()
    for name in review.pause_strategies:
        if name in known:
            state.ai_paused[name] = until
            changes.append(f"paused {name} until {until}")
    # Forget pauses that have expired.
    state.ai_paused = {n: u for n, u in state.ai_paused.items() if u >= today.isoformat()}
    state.ai_review = {"date": today.isoformat(), **review.model_dump()}
    return changes
