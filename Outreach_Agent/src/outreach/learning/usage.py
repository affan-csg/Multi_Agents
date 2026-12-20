"""A log of when the learning layer put guidance into a Gemini prompt (migration 017, ``learning_prompt_uses``).

It answers one question honestly: *is this insight / this example actually reaching Gemini?* A row means "this
guidance was in the prompt that was sent for this draft". It does NOT mean the guidance changed the email -- nothing
here can know that -- and the Dashboard words it that way ("included in N prompts").

Recording never raises and never blocks a draft; a failure is logged. A database without the table is noted once.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional

from ..db import SupabaseConn, utcnow
from . import snapshots

log = logging.getLogger("outreach.learning")

TABLE = "learning_prompt_uses"
_state: dict[str, Any] = {"missing_until": 0.0, "warned": False}


def reset_state() -> None:
    _state.update({"missing_until": 0.0, "warned": False})


def record_use(
    conn: SupabaseConn, *, purpose: str, insight_keys: tuple[str, ...] = (), optimization_keys: tuple[str, ...] = (),
    example_item_ids: tuple[str, ...] = (), context_chars: int = 0, item_id: Optional[str] = None,
    campaign_id: Optional[str] = None, research_domain: Optional[str] = None,
) -> bool:
    if not (insight_keys or optimization_keys or example_item_ids):
        return False
    if time.monotonic() < _state["missing_until"]:
        return False
    try:
        conn.insert(TABLE, [{
            "use_id": uuid.uuid4().hex, "purpose": purpose, "item_id": item_id, "campaign_id": campaign_id,
            "research_domain": research_domain, "insight_keys": list(insight_keys),
            "optimization_keys": list(optimization_keys), "example_item_ids": list(example_item_ids),
            "context_chars": int(context_chars), "created_at": utcnow().isoformat()}])
        return True
    except Exception as exc:                        # noqa: BLE001
        if snapshots.is_missing_table(exc, TABLE):
            _state["missing_until"] = time.monotonic() + 300.0
            if not _state["warned"]:
                _state["warned"] = True
                log.warning("learning: learning_prompt_uses is missing, so prompt use is NOT being logged. Apply "
                            "Outreach_Agent/migrations/017_draft_snapshots.sql.")
        else:
            log.exception("learning: could not log the prompt use for %s", research_domain or item_id)
        return False


def summary(conn: SupabaseConn, *, recent: int = 15) -> dict[str, Any]:
    """Counts per insight and per example, for the Dashboard. ``available`` is False when migration 017 is missing."""
    try:
        rows = conn.select(TABLE, order="created_at.desc")
    except Exception:                               # noqa: BLE001
        return {"available": False, "total_uses": 0, "by_insight": {}, "by_optimization": {}, "by_example": {},
                "by_purpose": {}, "recent": []}
    by_insight: dict[str, dict[str, Any]] = {}
    by_opt: dict[str, dict[str, Any]] = {}
    by_example: dict[str, dict[str, Any]] = {}
    by_purpose: dict[str, int] = {}
    for row in rows:
        by_purpose[row["purpose"]] = by_purpose.get(row["purpose"], 0) + 1
        for bucket, keys in ((by_insight, row.get("insight_keys")), (by_opt, row.get("optimization_keys")),
                             (by_example, row.get("example_item_ids"))):
            for key in keys or []:
                entry = bucket.setdefault(key, {"uses": 0, "last_used": row.get("created_at")})
                entry["uses"] += 1
    return {"available": True, "total_uses": len(rows), "by_insight": by_insight, "by_optimization": by_opt,
            "by_example": by_example, "by_purpose": by_purpose, "recent": rows[:recent]}
