"""Manual Top N refill: replacements for selected companies that have no usable email.

A run's Top N is recorded once and never edited (``handoff.advancement``, migration 019). A selected company
with no usable address keeps its place but is not handed on ("Needs contact"), so a Top 10 can end with fewer
than ten companies a person can write to. This module lets a person fill those empty places with the
next-ranked Tier A/B companies of the same run:

* ``plan`` only reads. It names the empty places, the replacement candidates in rank order, what each would
  cost in Hunter searches, and what this month's searches already used. It never searches anything.
* ``apply`` re-plans, accepts only companies that plan proposes, refuses unless the person approved at least the
  number of Hunter searches the plan could spend, and records the addition as its own append-only record
  (``handoff.REFILL_KEY``). The original selection, the companies it left out and their history stay exactly as
  they were. Hunter is searched only by the contact job the caller starts for the companies that need one.

Nothing here changes a score, a tier, a qualification or any evidence rule, and nothing is searched, qualified or
handed over automatically.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from . import contacts as contacts_mod
from . import db, geo_scope, handoff, jobs, recipients

# Hunter's free plan allows 25 searches a month. ``HUNTER_MONTHLY_SEARCHES`` says otherwise for a paid plan.
DEFAULT_MONTHLY_SEARCHES = 25


class RefillError(Exception):
    """A refill that cannot be made as asked; ``status`` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def monthly_searches() -> int:
    try:
        return max(int(os.environ.get("HUNTER_MONTHLY_SEARCHES") or DEFAULT_MONTHLY_SEARCHES), 0)
    except ValueError:
        return DEFAULT_MONTHLY_SEARCHES


def _month_start() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def hunter_budget(conn: Any) -> dict[str, Any]:
    """This month's Hunter searches as the app recorded them (a calendar month; Hunter's own billing month may
    start on another day). ``used`` is None when the record cannot be read."""
    limit = monthly_searches()
    try:
        used = db.hunter_search_count_since(conn, _month_start())
    except Exception:
        return {"monthly_limit": limit, "used_this_month": None, "remaining": None}
    return {"monthly_limit": limit, "used_this_month": used, "remaining": max(limit - used, 0)}


def _not_eligible(reason: str) -> dict[str, Any]:
    return {"eligible": False, "reason": reason, "open_slots": 0, "needs_contact": [], "added": [],
            "pending": [], "candidates": [], "skipped": [], "hunter": None}


def plan(conn: Any, run_id: str) -> dict[str, Any]:
    """What a refill of ``run_id`` would add. Read-only: no search, no write."""
    checkpoint = handoff.recorded_checkpoint(conn, run_id, strict=True)
    payload = (checkpoint or {}).get("payload") or {}
    original = payload.get("domains")
    if not isinstance(original, list):
        return _not_eligible("This run has no recorded Top N selection.")
    if payload.get("tiers"):
        return _not_eligible("This run selected every company of a tier, not a count, so there is no Top N "
                             "to refill; a lower tier is never added in its place.")
    top_n = int(payload.get("top_n") or len(original))
    added = handoff.refilled_domains(conn, run_id, strict=True)
    selected = list(original) + [d for d in added if d not in original]
    stored = db.contacts_by_domain(conn, selected)
    has_email = {d: recipients.has_usable(stored.get(d, [])) for d in selected}

    needs_contact = [d for d in original if not has_email[d]]
    filled = [d for d in added if has_email.get(d)]
    # An added company still waiting for its first search holds its place until the search has run; one that was
    # searched in full and has nothing gives its place back, so a person can choose another.
    pending = [d for d in added if not has_email.get(d) and not contacts_mod.completed_lookup(conn, d)]
    open_slots = max(len(needs_contact) - len(filled) - len(pending), 0)

    out: dict[str, Any] = {
        "eligible": True, "reason": None, "run_id": run_id, "top_n": top_n, "open_slots": open_slots,
        "needs_contact": needs_contact, "added": added, "pending": pending, "candidates": [], "skipped": [],
        "searches_per_company": len(contacts_mod.SEARCH_STEPS), "hunter": hunter_budget(conn),
    }
    if not open_slots:
        out["reason"] = ("Every selected company has a usable email." if not needs_contact
                         else "Every empty place already has a replacement.")
        out["max_searches"] = 0
        return out

    taken = set(selected)
    suppressed = db.load_suppression(conn)
    ranked = [r for r in db.get_scores(conn, run_id) if handoff.advances(r)]
    rest = [(rank, r) for rank, r in enumerate(ranked, start=1) if r["domain"] not in taken]
    stored_rest = db.contacts_by_domain(conn, [r["domain"] for _, r in rest])
    for rank, row in rest:
        if len(out["candidates"]) >= open_slots:
            break
        domain = row["domain"]
        entry = {"domain": domain, "name": row.get("name"), "rank": rank, "score": row.get("score"),
                 "tier": row.get("tier")}
        if domain in suppressed:
            out["skipped"].append({**entry, "reason": "on the do-not-contact list"})
        elif (company := db.get_company(conn, domain)) is None:
            out["skipped"].append({**entry, "reason": "no stored company record"})
        elif (outside := geo_scope.marked_outside(company, run_id)):
            out["skipped"].append({**entry, "reason": outside})
        elif recipients.has_usable(stored_rest.get(domain, [])):
            out["candidates"].append({**entry, "contact": "has_email", "max_searches": 0,
                                      "note": "A usable email is already stored; no Hunter search is needed."})
        elif (when := contacts_mod.completed_lookup(conn, domain)):
            out["skipped"].append({**entry, "reason": f"searched in full on {when[:10]} and no usable email was "
                                                      "found; not searched again for 30 days"})
        else:
            out["candidates"].append({**entry, "contact": "needs_search",
                                      "max_searches": len(contacts_mod.SEARCH_STEPS),
                                      "note": "No usable email stored. A search takes up to "
                                              f"{len(contacts_mod.SEARCH_STEPS)} Hunter searches and may find none."})
    out["max_searches"] = sum(c["max_searches"] for c in out["candidates"])
    return out


def apply(conn: Any, run_id: str, domains: list[str], approved_searches: int) -> dict[str, Any]:
    """Record ``domains`` as added to the run's Top N. They must be companies ``plan`` proposes right now, and
    ``approved_searches`` must cover the most Hunter searches they could spend. Returns what to search next
    (``search_domains``); the caller starts that contact job, so Hunter is never reached from here."""
    current = plan(conn, run_id)
    if not current["eligible"]:
        raise RefillError(current["reason"])
    if not domains:
        raise RefillError("Choose at least one company to add.", 400)
    if len(set(domains)) != len(domains):
        raise RefillError("A company was chosen twice.", 400)
    proposed = {c["domain"]: c for c in current["candidates"]}
    unknown = [d for d in domains if d not in proposed]
    if unknown:
        raise RefillError("The proposal has changed since it was shown (" + ", ".join(unknown)
                          + " is no longer offered). Review the new proposal and try again.")
    chosen = [proposed[d] for d in domains]
    needed = sum(c["max_searches"] for c in chosen)
    if approved_searches < needed:
        raise RefillError(f"These companies could use up to {needed} Hunter searches; approve at least that many "
                          f"to continue (approved: {approved_searches}).", 400)
    remaining = (current["hunter"] or {}).get("remaining")
    if needed and remaining is not None and needed > remaining:
        raise RefillError(f"Up to {needed} Hunter searches are needed but only {remaining} remain this month "
                          f"({current['hunter']['used_this_month']} of {current['hunter']['monthly_limit']} used).")
    record = {
        "run_id": run_id, "source": "manual", "domains": [c["domain"] for c in chosen],
        "replaces": current["needs_contact"], "candidates": chosen, "approved_searches": int(approved_searches),
        "max_searches": needed, "hunter": current["hunter"],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    jobs.record_run_checkpoint(conn, run_id, handoff.REFILL_KEY, record)
    return {"run_id": run_id, "added": record["domains"], "max_searches": needed,
            "search_domains": [c["domain"] for c in chosen if c["max_searches"]]}
