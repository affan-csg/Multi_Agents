"""Insights built from the email lifecycle (``draft_snapshots``): what people change, and whether editing pays.

Two families, both written to ``learning_insights`` through the engine's usual persist-with-history path:

1. **Editing habits** (``edit_pattern:<key>``): across the items where BOTH the first AI draft (captured live, never a
   backfilled stand-in) and a person's version exist, how often each named pattern (``style.PATTERNS``) shows up.
   This is a description of what reviewers do. It is not validated against outcomes, and it says so in its text.
   ``active`` needs at least ``MIN_EVIDENCE_FOR_ANY_INSIGHT`` such pairs and the pattern in at least
   ``RECURRING_MIN_PCT`` of them.
2. **Outcome-linked** (``human_edited_vs_ai_only`` and ``edit_outcome:<key>``): reply rates of MATURE, SENT emails,
   edited vs unedited, and with vs without a pattern -- only with ``MIN_GROUP_SIZE`` emails in each group and the
   engine's effect-size gate (``compute_confidence``). An observed difference between groups is a correlation:
   the wording says "had a higher reply rate", never "caused".

Nothing here writes anything but ``learning_insights`` (through the engine) and nothing is applied to a draft except
through ``context.py``, which only injects ``active`` insights.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from ..db import PROSPECT_FACTS, SupabaseConn, utcnow
from . import outcomes, snapshots, style
from .engine import (
    HIGH_CONFIDENCE_MIN,
    MEDIUM_CONFIDENCE_MIN,
    MIN_EVIDENCE_FOR_ANY_INSIGHT,
    _GroupResult,
    _outcome_linked_insight,
    _rate,
)
from .models import Confidence, LearningInsight

log = logging.getLogger("outreach.learning")

#: A pattern is a *recurring* habit only when it shows in at least this share of the compared edits.
RECURRING_MIN_PCT = 30.0
#: An outcome comparison is only listed once each side has this many mature sent emails (it is still
#: ``insufficient_data`` until the engine's own sample-size gates pass).
_MIN_TO_REPORT = 5


def _tier(n: int) -> Confidence:
    return "high" if n >= HIGH_CONFIDENCE_MIN else "medium" if n >= MEDIUM_CONFIDENCE_MIN else "low"


def edit_pairs(conn: SupabaseConn, by_item: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Every item with a real (original AI draft, person's version) pair, with the style features of both."""
    prospects = {p["research_domain"]: p for p in conn.select("prospects", select=PROSPECT_FACTS)}
    out = []
    for item_id, snaps in by_item.items():
        pair = snapshots.edit_pair(snaps)
        if pair is None or snapshots.is_synthetic(pair[0].get("research_domain")):
            continue
        first, final = pair
        tokens = style.tokens_for(prospects.get(first["research_domain"]) or {"research_domain": first["research_domain"],
                                                                            "contact_name": first.get("contact_name")})
        before, after = style.features_for_pair(first.get("subject"), first.get("body"), final.get("subject"),
                                                final.get("body"), tokens)
        out.append({"item_id": item_id, "campaign_id": first["campaign_id"], "kind": final["kind"],
                    "before": before, "after": after, "flags": style.pattern_flags(before, after)})
    return out


def pattern_table(pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every named pattern with how often it appears among the pairs (always returned, so the Dashboard can say
    'seen in 3 of 8 edits so far' instead of hiding what is too small to generalise)."""
    n = len(pairs)
    rows = []
    for key, (label, _verb) in style.PATTERNS.items():
        count = sum(1 for p in pairs if p["flags"].get(key))
        pct = _rate(count, n)
        if n >= MIN_EVIDENCE_FOR_ANY_INSIGHT and pct >= RECURRING_MIN_PCT:
            status = "active"
        elif n >= MIN_EVIDENCE_FOR_ANY_INSIGHT:
            status = "not_recurring"
        else:
            status = "insufficient_data"
        rows.append({"pattern_key": key, "label": label, "count": count, "n": n, "pct": pct, "status": status,
                     "confidence": _tier(n) if status == "active" else None})
    return sorted(rows, key=lambda r: (-r["count"], r["pattern_key"]))


def habit_insights(pairs: list[dict[str, Any]]) -> list[LearningInsight]:
    n = len(pairs)
    insights = []
    campaigns = sorted({p["campaign_id"] for p in pairs})
    now = utcnow()
    for row in pattern_table(pairs):
        if row["count"] == 0:
            continue
        verb = style.PATTERNS[row["pattern_key"]][1]
        matching = [p["item_id"] for p in pairs if p["flags"].get(row["pattern_key"])]
        insights.append(LearningInsight(
            pattern_key=f"edit_pattern:{row['pattern_key']}", pattern_label=f"Editing habit: {row['label'].lower()}",
            category="human_edit_pattern",
            description=(f"Reviewers {verb} in {row['pct']}% of the AI drafts they changed "
                         f"({row['count']} of {n} edits; an editing habit, not validated against replies)."),
            evidence_count=n,
            metric_comparison={"kind": "editing_habit", "matching": row["count"], "total": n, "pct": row["pct"],
                               "basis": "first AI draft vs the person's version"},
            confidence=row["confidence"] or "low",
            status="active" if row["status"] == "active" else "insufficient_data",
            evidence_campaign_ids=campaigns, evidence_item_ids=matching[:50], last_updated_at=now))
    return insights


def _group(label: str, rows: list[dict[str, Any]]) -> _GroupResult:
    replied = sum(1 for r in rows if r["replied"])
    return _GroupResult(label=label, n=len(rows), reply_rate=_rate(replied, len(rows)), item_ids=[r["item_id"] for r in rows])


def outcome_insights(cohort: list[dict[str, Any]], pairs: list[dict[str, Any]]) -> list[LearningInsight]:
    """Reply rates over MATURE sent emails only. ``cohort`` is ``outcomes.sent_cohort``."""
    mature = [r for r in cohort if r["mature"]]
    out: list[LearningInsight] = []

    edited = [r for r in mature if r["lineage"] == outcomes.EDITED]
    plain = [r for r in mature if r["lineage"] == outcomes.UNEDITED]
    if edited and plain:
        out.append(_outcome_linked_insight(
            "human_edited_vs_ai_only", "Human-edited vs unedited AI emails", "edit_vs_unedited",
            "Sent emails a person edited had a different reply rate than sent emails sent as the model wrote them.",
            _group("Human-edited", edited), _group("Unedited AI", plain), {r["campaign_id"] for r in edited + plain}))

    by_item = {p["item_id"]: p for p in pairs}
    pair_rows = [dict(r, flags=by_item[r["item_id"]]["flags"]) for r in mature if r["item_id"] in by_item]
    for key, (label, _verb) in style.PATTERNS.items():
        with_p = [r for r in pair_rows if r["flags"].get(key)]
        without = [r for r in pair_rows if not r["flags"].get(key)]
        if len(with_p) < _MIN_TO_REPORT or len(without) < _MIN_TO_REPORT:
            continue                                  # too few to even list; the engine's own gates decide 'active'
        out.append(_outcome_linked_insight(
            f"edit_outcome:{key}", f"Reply rate when the edit: {label.lower()}", "human_edit_pattern",
            f"Sent emails where the edit '{label.lower()}' had a different reply rate than edited emails without it.",
            _group(label, with_p), _group("Without it", without), {r["campaign_id"] for r in with_p + without}))
    return out


def compute(conn: SupabaseConn) -> list[LearningInsight]:
    """All snapshot-based insights. Returns [] (and logs why) when the lifecycle table is not there yet."""
    if not snapshots.table_available(conn):
        log.info("learning: draft_snapshots not available; lifecycle insights skipped")
        return []
    by_item = snapshots.by_item(snapshots.list_snapshots(conn))
    pairs = edit_pairs(conn, by_item)
    cohort = outcomes.sent_cohort(conn, snaps_by_item=by_item)
    return habit_insights(pairs) + outcome_insights(cohort, pairs)
