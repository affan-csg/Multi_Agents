"""The campaign-level quality gate: every unsent draft is judged on its own AND against the campaign it sits in, a draft
that fails is improved and re-checked, and what still fails is shown as a reason to read it before approving.

This module only ORCHESTRATES. The rules live where they always did (``draft_quality.evaluate``: facts, confirmed CSG
claims, repetition, generic or weak writing; ``positioning``: what may be said about CSG) and the writing is done by the
ordinary drafting entry point (``personalize.draft_message``, which retries on its own). Nothing here loosens a rule,
approves, promotes, holds, blocks or sends: it can change the text only of a draft that was written by the model and has
never been touched by a person, and it never moves an item between stages.

Where it runs (always as part of a write the person already asked for, never on a GET):
* campaign creation, "add prospects" and an import into a campaign (``ingest._create_items``), for the items just made;
* ``POST /campaigns/{id}/refresh-quality`` (dry run unless ``apply``), which only re-checks and records.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from . import llm
from . import db, draft_quality, draft_review, recipients, verified
from .config import Config
from .models import OutreachItem

SOURCE = "campaign_review"


def reasons(quality: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """Why a stored result says "read this before approving": each unresolved issue as ``code`` / ``severity`` /
    ``message`` / ``detail``. Empty for a clean result or no result."""
    return [{"code": i.get("code"), "severity": i.get("severity"), "message": i.get("message"), "detail": i.get("detail")}
            for i in draft_quality.unresolved_in((quality or {}).get("issues") or [])]


def _may_redraft(item: OutreachItem, recorded: Optional[dict[str, Any]], history: list[Any]) -> bool:
    """Only a draft the model wrote and no person has touched, that was fine when it was made and became a problem
    because of the campaign around it, and that this gate has not already redrafted. A draft that failed on its own
    already used its retries at creation; it is reported, not retried again."""
    if item.stage != "needs_review" or item.personalized_from in draft_review.EDITED_SOURCES \
            or item.personalized_from in (None, "", "template_only"):
        return False
    if recorded is not None and draft_quality.unresolved_in(recorded.get("issues") or []):
        return False
    return not any(e.event_type == draft_quality.QUALITY_EVENT and (e.detail or {}).get("source") == SOURCE
                   and (e.detail or {}).get("repaired") for e in history)


def _redraft(cfg: Config, item: OutreachItem, prospect: Any, others: list[Any], recorded: Optional[dict[str, Any]]):
    from . import personalize
    avoid = ((recorded or {}).get("opening_style"), (recorded or {}).get("cta_style"))
    drafted = personalize.draft_message(cfg, prospect, siblings=[s for s in others if s.item_id != item.item_id],
                                        avoid=avoid if any(avoid) else None, previous=(item.subject or "", item.body or ""))
    if getattr(drafted, "failure", None) is not None or getattr(drafted, "quality", None) is None \
            or drafted.personalized_from == "template_only" \
            or (drafted.subject, drafted.body) == (item.subject, item.body):
        return None
    return drafted


def settle_campaign(conn: Any, cfg: Config, campaign_id: str, *, item_ids: Optional[Iterable[str]] = None,
                    redraft: bool = True) -> dict[str, Any]:
    """Judge each (given) ``needs_review`` draft against the campaign as it NOW stands -- later drafts included, which
    a draft written first never saw -- improve the ones the campaign made unresolved, and keep every result that is new.

    Returns ``{"checked", "redrafted", "recorded", "unresolved"}``. Never raises for one item's trouble: the draft
    simply keeps the result it had."""
    wanted = set(item_ids) if item_ids is not None else None
    items = [i for i in db.list_items(conn, campaign_id=campaign_id)
             if i.stage == "needs_review" and (i.subject or "").strip() and (i.body or "").strip()
             and (wanted is None or i.item_id in wanted)]
    out = {"checked": 0, "redrafted": 0, "recorded": 0, "unresolved": 0}
    if not items:
        return out
    prospects = db.prospects_by_domain(conn, sorted({i.research_domain for i in items}))
    for item in items:
        try:
            prospect = prospects.get(item.research_domain)
            # read fresh for every item: an earlier redraft in this loop changes what the next one is compared with
            others = draft_quality.siblings_for(conn, campaign_id)
            report = draft_quality.check_stored(cfg, item, prospect, others)
            if report is None:
                continue
            out["checked"] += 1
            recorded = draft_quality.quality_by_item(conn, [item.item_id]).get(item.item_id)
            redrafted = False
            if redraft and report.unresolved():
                history = db.events_by_item(conn, [item.item_id], event_type=draft_quality.QUALITY_EVENT).get(item.item_id, [])
                if _may_redraft(item, recorded, history):
                    with llm.campaign_context(conn, campaign_id):
                        drafted = _redraft(cfg, item, recipients.for_item(prospect, item), others, recorded)
                    # kept only when the SAME checker scores it strictly better: a rewrite never wins by a looser rule
                    if drafted is not None and drafted.quality.score < report.score:
                        db.update_item_fields(conn, item.item_id, subject=drafted.subject, body=drafted.body,
                                              personalized_from=drafted.personalized_from)
                        from .learning import snapshots as lifecycle
                        lifecycle.capture(conn, item.item_id, lifecycle.AI_DRAFT, source="quality_gate", actor="system")
                        report, redrafted = drafted.quality, True
                        out["redrafted"] += 1
            changed = recorded is None or recorded.get("stale") or \
                draft_quality.summarize(recorded) != draft_quality.summarize(report.as_dict())
            if changed or redrafted:
                draft_quality.record(conn, item.item_id, report, source=SOURCE, evidence=verified.EVIDENCE_MARK, repaired=redrafted)
                out["recorded"] += 1
            if report.unresolved():
                out["unresolved"] += 1
        except Exception:  # pragma: no cover - the gate must never block a campaign or lose a draft
            continue
    return out
