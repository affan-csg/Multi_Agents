"""A daily ceiling on what drafting, repairs and replies may spend on Gemini.

``OUTREACH_GEMINI_DAILY_MAX_USD``. Unset (the default) there is no ceiling. Once set, ``llm.generate`` sends
nothing that would pass it for the current UTC day; the draft falls back to the template and is held for a
person, the same as any other model failure. The day's spend is read from the recorded usage once, so a restart
does not start again from zero, then counted in memory. Estimates at list price.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from . import cost

ENV_LIMIT = "OUTREACH_GEMINI_DAILY_MAX_USD"
EXPECTED_USD = 0.05          # more than a draft or a reply has cost
_LOCK = threading.Lock()
_DAY: Optional[str] = None
_SPENT = 0.0


def limit() -> Optional[float]:
    try:
        value = float(os.environ.get(ENV_LIMIT, "").strip() or 0)
    except ValueError:
        return None
    return value if value > 0 else None


def _recorded(day: str) -> float:
    total, offset = 0.0, 0
    try:
        from . import db

        conn = db.connect()
        while True:
            rows = conn.select("api_usage", provider="eq.gemini", agent="eq.outreach",
                               created_at=f"gte.{day}T00:00:00+00:00", select="est_cost_usd", order="id",
                               limit=1000, offset=offset)
            total += sum(float(r.get("est_cost_usd") or 0.0) for r in rows)
            if len(rows) < 1000:
                return total
            offset += len(rows)
    except Exception:
        return total


def _today() -> str:
    """The current UTC day, with its spend loaded. Call with the lock held."""
    global _DAY, _SPENT
    day = datetime.now(timezone.utc).date().isoformat()
    if day != _DAY:
        _DAY, _SPENT = day, _recorded(day)
    return day


def allows_request() -> bool:
    ceiling = limit()
    if ceiling is None:
        return True
    with _LOCK:
        _today()
        return _SPENT + EXPECTED_USD <= ceiling


def add(response: Any, model: str) -> None:
    """Count one reply. Never raises."""
    global _SPENT
    if limit() is None:
        return
    try:
        meta = getattr(response, "usage_metadata", None)
        usd = cost.estimate_cost(cost.extract_tokens(meta, response), model, getattr(meta, "traffic_type", None))
        with _LOCK:
            _today()
            _SPENT += usd or 0.0
    except Exception:
        pass


def reset() -> None:
    global _DAY, _SPENT
    with _LOCK:
        _DAY, _SPENT = None, 0.0
