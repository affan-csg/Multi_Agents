"""Read-only HTTP routes behind the Dashboard's "Feedback pipeline" tab (``/learning/feedback/*``).

Every route here only READS: no recompute, no write, no model call, no email. What they show is what the capture,
analysis and prompt layers recorded -- including what they could NOT conclude (too few edits, no mature sent emails,
a migration not applied yet), said plainly instead of hidden.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException

from .. import db
from . import db as learning_db
from . import edit_insights, examples as examples_mod, outcomes, snapshots, style, usage
from .context import _example_settings, render_insight_line, select_insights
from .engine import MIN_EFFECT_SIZE_PP, MIN_EVIDENCE_FOR_ANY_INSIGHT, MIN_GROUP_SIZE

router = APIRouter(prefix="/learning/feedback", tags=["learning"])

MIGRATION = "017_draft_snapshots.sql"


def _note_if_missing(available: bool) -> Optional[str]:
    return None if available else (f"The email lifecycle is not being recorded yet: apply migration {MIGRATION} in the "
                                   "Outreach Supabase project. Until then only the older edit history is available.")


@router.get("/overview")
def feedback_overview() -> dict[str, Any]:
    from ..config import load_config
    conn = db.connect()
    try:
        available = snapshots.table_available(conn)
        all_snaps = snapshots.list_snapshots(conn) if available else []
        by_item = snapshots.by_item(all_snaps)
        kinds: dict[str, int] = {}
        for s in all_snaps:
            kinds[s["kind"]] = kinds.get(s["kind"], 0) + 1
        eligible, excluded = examples_mod.collect(conn) if available else ([], [])
        reasons: dict[str, int] = {}
        for e in excluded:
            reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
        try:
            enabled, per_prompt = _example_settings(load_config())
        except Exception:                                   # noqa: BLE001
            enabled, per_prompt = True, examples_mod.DEFAULT_MAX_EXAMPLES
        cohort = outcomes.sent_cohort(conn, snaps_by_item=by_item)
        pairs = edit_insights.edit_pairs(conn, by_item) if available else []
        return {
            "migration": {"file": MIGRATION, "applied": available, "message": _note_if_missing(available)},
            "capture": {
                "snapshots": len(all_snaps), "by_kind": kinds, "items_with_snapshots": len(by_item),
                "items_with_original_ai": sum(1 for v in by_item.values() if snapshots.original_ai(v)),
                "items_with_typed_edit": sum(1 for v in by_item.values() if any(s["kind"] == snapshots.HUMAN_EDIT for s in v)),
                "items_with_directed_revision": sum(1 for v in by_item.values() if any(s["kind"] == snapshots.REVISION for s in v)),
                "items_approved": sum(1 for v in by_item.values() if any(s["kind"] == snapshots.APPROVED for s in v)),
                "items_sent_recorded": sum(1 for v in by_item.values() if any(s["kind"] == snapshots.SENT for s in v)),
                "backfilled_snapshots": sum(1 for s in all_snaps if s.get("backfilled")),
                "comparable_edit_pairs": len(pairs),
                "capture_failures": snapshots.failure_count(conn),
            },
            "examples": {
                "enabled": enabled, "max_per_prompt": per_prompt, "eligible": len(eligible),
                "with_positive_reply": sum(1 for e in eligible if e.outcome == examples_mod.POSITIVE),
                "style_only": sum(1 for e in eligible if e.outcome != examples_mod.POSITIVE),
                "excluded": reasons, "from_backfill": sum(1 for e in eligible if e.backfilled),
            },
            "outcomes": outcomes.summarize(cohort),
            "thresholds": {"min_edits_for_pattern": MIN_EVIDENCE_FOR_ANY_INSIGHT, "min_group_size": MIN_GROUP_SIZE,
                           "min_effect_pct_points": MIN_EFFECT_SIZE_PP, "recurring_pattern_pct": edit_insights.RECURRING_MIN_PCT,
                           "maturity_days": learning_db.MATURITY_DAYS},
        }
    finally:
        conn.close()


@router.get("/items")
def feedback_items(limit: int = 100) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        by_item = snapshots.by_item(snapshots.list_snapshots(conn)) if snapshots.table_available(conn) else {}
        items = {i["item_id"]: i for i in conn.select("outreach_items")}
        prospects = {p["research_domain"]: p for p in conn.select("prospects", select=db.PROSPECT_FACTS)}
        rows = []
        for item_id, snaps in by_item.items():
            item = items.get(item_id)
            if item is None or snapshots.is_synthetic(item.get("research_domain")):
                continue
            summary = snapshots.lifecycle_summary(snaps)
            rows.append({
                "item_id": item_id, "research_domain": item["research_domain"],
                "company": (prospects.get(item["research_domain"]) or {}).get("name") or item["research_domain"],
                "campaign_id": item["campaign_id"], "stage": item.get("stage"), "sent_at": item.get("sent_at"),
                "lineage": outcomes.lineage(snaps), **summary,
                "last_snapshot_at": snaps[-1].get("created_at"),
            })
        rows.sort(key=lambda r: r["last_snapshot_at"] or "", reverse=True)
        return rows[:max(1, min(limit, 500))]
    finally:
        conn.close()


@router.get("/items/{item_id}")
def feedback_item(item_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(404, f"{item_id} not found")
        snaps = snapshots.list_snapshots(conn, item_id=item_id) if snapshots.table_available(conn) else []
        prospect = db.get_prospect(conn, item.research_domain)
        pair = snapshots.edit_pair(snaps)
        patterns: list[dict[str, Any]] = []
        if pair is not None:
            before, after = style.features_for_pair(pair[0].get("subject"), pair[0].get("body"), pair[1].get("subject"),
                                                    pair[1].get("body"), style.tokens_for(prospect))
            flags = style.pattern_flags(before, after)
            patterns = [{"pattern_key": k, "label": style.PATTERNS[k][0]} for k, hit in flags.items() if hit]
        notes = []
        if snaps and snapshots.original_ai(snaps) is None:
            notes.append("The original AI draft was not recorded for this email (it was edited before drafts were kept). "
                         "Only the text it holds now is shown; nothing has been reconstructed.")
        if not snaps:
            notes.append("No lifecycle snapshots exist for this email yet.")
        return {"item_id": item_id, "research_domain": item.research_domain, "stage": item.stage, "sent_at": item.sent_at,
                "company": prospect.name if prospect else item.research_domain,
                "snapshots": [{k: s.get(k) for k in ("snapshot_id", "kind", "source", "actor", "created_at", "backfilled",
                                                    "original_ai_available", "subject", "body", "instruction", "detail",
                                                    "to_email", "contact_name")} for s in snaps],
                "compared": {"before": pair[0]["snapshot_id"], "after": pair[1]["snapshot_id"]} if pair else None,
                "detected_patterns": patterns, "notes": notes, "lineage": outcomes.lineage(snaps)}
    finally:
        conn.close()


@router.get("/patterns")
def feedback_patterns() -> dict[str, Any]:
    conn = db.connect()
    try:
        available = snapshots.table_available(conn)
        by_item = snapshots.by_item(snapshots.list_snapshots(conn)) if available else {}
        pairs = edit_insights.edit_pairs(conn, by_item) if available else []
        table = edit_insights.pattern_table(pairs)
        prospects = {p["research_domain"]: p for p in conn.select("prospects", select=db.PROSPECT_FACTS)}
        human_rows, ai_rows = [], []
        for item_id, snaps in by_item.items():
            if snapshots.is_synthetic(snaps[-1]["research_domain"]):
                continue
            last = snaps[-1]
            tokens = style.tokens_for(prospects.get(last["research_domain"]))
            f = style.features(last.get("subject"), last.get("body"), tokens)
            kinds = {s["kind"] for s in snaps}
            if snapshots.HUMAN_EDIT in kinds and last["kind"] not in (snapshots.AI_DRAFT, snapshots.REVISION):
                human_rows.append(f)
            elif outcomes.lineage(snaps) == outcomes.UNEDITED and snapshots.SENT in kinds:
                ai_rows.append(f)
        cohort = outcomes.sent_cohort(conn, snaps_by_item=by_item)
        summary = outcomes.summarize(cohort)
        edited, plain = summary["mature_by_lineage"][outcomes.EDITED], summary["mature_by_lineage"][outcomes.UNEDITED]
        comparable = edited["n"] >= MIN_GROUP_SIZE and plain["n"] >= MIN_GROUP_SIZE
        return {
            "migration": {"file": MIGRATION, "applied": available, "message": _note_if_missing(available)},
            "edit_pairs": len(pairs), "patterns": table,
            "enough_edits_to_generalise": len(pairs) >= MIN_EVIDENCE_FOR_ANY_INSIGHT,
            "style_human_written": style.summarize(human_rows), "style_unedited_ai": style.summarize(ai_rows),
            "edited_vs_unedited": {
                "edited": edited, "unedited_ai": plain, "unknown_lineage": summary["mature_by_lineage"][outcomes.UNKNOWN],
                "comparable": comparable,
                "statement": ("Both groups have enough mature sent emails to compare; any gap is an observed correlation, not a cause."
                              if comparable else
                              f"Not enough to compare yet: each group needs at least {MIN_GROUP_SIZE} sent emails that are "
                              f"{learning_db.MATURITY_DAYS}+ days old (edited: {edited['n']}, unedited AI: {plain['n']}). "
                              "No conclusion is drawn."),
            },
        }
    finally:
        conn.close()


@router.get("/examples")
def feedback_examples() -> dict[str, Any]:
    conn = db.connect()
    try:
        eligible, excluded = examples_mod.collect(conn)
        return {"eligible": [e.public() for e in eligible], "excluded": excluded,
                "note": "Only emails a person typed qualify. A pending or merely sent email is a style example; only a "
                        "recorded positive reply ranks an example higher. Examples are redacted before a prompt."}
    finally:
        conn.close()


@router.get("/examples/{item_id}/preview")
def feedback_example_preview(item_id: str) -> dict[str, Any]:
    """Exactly what Gemini would be shown for this example (redacted), so a person can check nothing leaks."""
    conn = db.connect()
    try:
        match = next((e for e in examples_mod.collect(conn)[0] if e.item_id == item_id), None)
        if match is None:
            raise HTTPException(404, f"{item_id} is not an eligible example")
        subject, core = examples_mod.shown_text(match)
        return {"item_id": item_id, "shown_subject": subject, "shown_body": core, "outcome": match.outcome,
                "outcome_label": examples_mod.OUTCOME_LABEL[match.outcome]}
    finally:
        conn.close()


@router.get("/prompt-usage")
def feedback_prompt_usage() -> dict[str, Any]:
    conn = db.connect()
    try:
        used = usage.summary(conn)
        active = select_insights(conn, recompute=False)
        active_keys = {i.pattern_key for i in active}
        every = learning_db.list_insights(conn)
        rows = []
        for i in sorted(every, key=lambda x: (x.status != "active", -x.evidence_count)):
            u = used["by_insight"].get(i.pattern_key, {"uses": 0, "last_used": None})
            injected_now = i.pattern_key in active_keys
            rows.append({
                "pattern_key": i.pattern_key, "label": i.pattern_label, "category": i.category, "status": i.status,
                "confidence": i.confidence, "evidence_count": i.evidence_count,
                "in_prompts_now": injected_now,
                "why_not": None if injected_now else (
                    "not enough evidence yet (below the sample-size or effect-size gate)" if i.status == "insufficient_data"
                    else "active, but outside the strongest five"),
                "prompt_line": render_insight_line(i) if injected_now else None,
                "included_in_prompts": u["uses"], "last_included_at": u["last_used"],
            })
        return {"usage_logging": {"applied": used["available"], "message": _note_if_missing(used["available"])},
                "total_prompts_with_guidance": used["total_uses"], "by_purpose": used["by_purpose"],
                "insights": rows, "example_uses": used["by_example"],
                "wording": "'Included in prompts' means the guidance was in the prompt sent to Gemini; it does not prove it changed the email.",
                "recent": used["recent"]}
    finally:
        conn.close()
