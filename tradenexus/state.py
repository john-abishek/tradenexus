"""What the bot remembers between runs: tuned parameters, peak equity, AI
review decisions, and a journal of runs and orders.

Two backends: a local JSON file (default) and Supabase (when SUPABASE_URL is
set), so scheduled runs on a fresh machine still remember everything.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


@dataclass
class BotState:
    params: dict[str, dict] = field(default_factory=dict)
    peak_equity: float = 0.0
    last_equity: float | None = None
    ai_risk_multiplier: float = 1.0
    ai_paused: dict[str, str] = field(default_factory=dict)  # strategy -> paused until (ISO date)
    ai_review: dict = field(default_factory=dict)
    last_tune: str | None = None
    tune_history: list[dict] = field(default_factory=list)
    last_run: str | None = None
    # Configured strategies (StrategySpec dicts). Empty means the factory set.
    strategies: list[dict] = field(default_factory=list)
    # Live service settings (LiveControls fields). Empty means defaults.
    controls: dict = field(default_factory=dict)
    # Dashboard kill switch: target zero exposure until switched off.
    halted: bool = False

    def active_pauses(self, today: str) -> set[str]:
        return {name for name, until in self.ai_paused.items() if until >= today}

    def strategy_specs(self):
        from .strategies import specs_from_state

        return specs_from_state(self.strategies)

    @classmethod
    def from_dict(cls, data: dict) -> "BotState":
        """Load saved state, ignoring fields this version doesn't know."""
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LocalStore:
    def __init__(self, path: str):
        self.path = path
        self.journal_path = os.path.join(os.path.dirname(path) or ".", "journal.jsonl")

    def load(self) -> BotState:
        if not os.path.exists(self.path):
            return BotState()
        with open(self.path) as f:
            return BotState.from_dict(json.load(f))

    def save(self, state: BotState) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(asdict(state), f, indent=2, default=str)
        os.replace(tmp, self.path)

    def journal(self, kind: str, payload: dict) -> None:
        os.makedirs(os.path.dirname(self.journal_path) or ".", exist_ok=True)
        with open(self.journal_path, "a") as f:
            f.write(json.dumps({"at": now_iso(), "kind": kind, **payload}, default=str) + "\n")

    def recent(self, limit: int = 100) -> list[dict]:
        """The newest journal entries, newest first."""
        if not os.path.exists(self.journal_path):
            return []
        with open(self.journal_path, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out


class SupabaseStore:
    """Keeps state in the ``bot_state`` table and the journal in ``bot_journal``
    (see supabase/migrations). Uses the REST API with the service role key."""

    def __init__(self, url: str, key: str):
        import requests

        self.http = requests.Session()
        self.http.headers.update(
            {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        )
        self.base = url.rstrip("/") + "/rest/v1"

    def load(self) -> BotState:
        r = self.http.get(f"{self.base}/bot_state", params={"id": "eq.main", "select": "state"}, timeout=30)
        r.raise_for_status()
        rows = r.json()
        return BotState.from_dict(rows[0]["state"]) if rows else BotState()

    def save(self, state: BotState) -> None:
        r = self.http.post(
            f"{self.base}/bot_state",
            headers={"Prefer": "resolution=merge-duplicates"},
            data=json.dumps({"id": "main", "state": asdict(state), "updated_at": now_iso()}, default=str),
            timeout=30,
        )
        r.raise_for_status()

    def journal(self, kind: str, payload: dict) -> None:
        r = self.http.post(
            f"{self.base}/bot_journal",
            data=json.dumps({"kind": kind, "payload": payload}, default=str),
            timeout=30,
        )
        r.raise_for_status()

    def load_doc(self, name: str):
        """A named JSON document kept next to the state (e.g. the prediction log)."""
        r = self.http.get(f"{self.base}/bot_state", params={"id": f"eq.{name}", "select": "state"}, timeout=30)
        r.raise_for_status()
        rows = r.json()
        return rows[0]["state"] if rows else None

    def save_doc(self, name: str, data) -> None:
        r = self.http.post(
            f"{self.base}/bot_state",
            headers={"Prefer": "resolution=merge-duplicates"},
            data=json.dumps({"id": name, "state": data, "updated_at": now_iso()}, default=str),
            timeout=30,
        )
        r.raise_for_status()

    def recent(self, limit: int = 100) -> list[dict]:
        r = self.http.get(f"{self.base}/bot_journal",
                          params={"select": "at,kind,payload", "order": "at.desc", "limit": str(limit)}, timeout=30)
        r.raise_for_status()
        return [{"at": row["at"], "kind": row["kind"], **(row["payload"] or {})} for row in r.json()]


def open_store(settings):
    if settings.state_backend == "supabase":
        if not (settings.supabase_url and settings.supabase_key):
            raise RuntimeError("Supabase state needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY")
        return SupabaseStore(settings.supabase_url, settings.supabase_key)
    return LocalStore(settings.state_path)
