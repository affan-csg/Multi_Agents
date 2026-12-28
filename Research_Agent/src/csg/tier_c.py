"""Hand a run's Tier C companies to Outreach after its selection was recorded.

A run records its Top-N selection once and never edits it (``handoff.advancement``, migration 019). A run that
selected a count, "All Tier A" or "All Tier A + B" therefore never advanced its Tier C companies, and nothing
could add them: the refill only fills empty places with Tier A/B and refuses a tier selection. This module adds
the Tier C companies of a run to its selection as a separate, append-only record (``handoff.TIER_C_KEY``), the
way ``refill`` does, so the same run can hand them over without being researched, scored or qualified again.

* ``plan`` only reads. It lists the Tier C companies the run scored that may be added (and who may not, and why).
* ``apply`` re-plans, accepts only companies ``plan`` proposes, and records them. The original selection, the
  companies it left out and their history stay exactly as they were.
* ``exclude`` keeps chosen Tier C companies out of every later addition for good (a record of its own, with the
  reason), so a company a person decided against cannot be added by a later command run without ``--domains``.

What makes a company eligible is what already makes a Tier A/B company eligible for the selection, nothing looser:
the tier is the one scoring assigned to this run's own score row (never a score read as a tier), the score is not
disqualified, its input snapshot was recorded, the company is stored and it is not on the do-not-contact list.
Tier D is never eligible, whatever its score. Nothing here scores, qualifies, searches for a contact or calls a
provider; a company with no contact waits in Outreach's Manual Review as "Contact needed", like any other.
"""

from __future__ import annotations

import copy
import hashlib
from datetime import datetime, timezone
from typing import Any, Optional

from . import db, geo_scope, handoff, jobs, snapshots

TIER = "C"
# Tier C companies a person decided must NOT be added to this run (``exclude``): a third append-only record kind
# beside the additions. It is never read as a selection -- it only keeps a company out of ``plan``'s candidates.
EXCLUDED_KEY = "advancement_tier_c_excluded"


class TierCError(Exception):
    """Tier C companies that cannot be added as asked; ``status`` is the HTTP status an API would answer with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _not_eligible(reason: str) -> dict[str, Any]:
    return {"eligible": False, "reason": reason, "candidates": [], "skipped": [], "already_added": []}


def excluded(conn: Any, run_id: str) -> dict[str, str]:
    """The Tier C companies a person excluded from this run's addition, each with the reason given. Read-only. A store
    that cannot be read raises ``SelectionReadError``: with the exclusions unknown nothing may be proposed."""
    try:
        found = jobs.list_run_checkpoints(conn, run_id, EXCLUDED_KEY)
    except Exception as exc:
        raise handoff.SelectionReadError(
            f"could not read the Tier C exclusions of run {run_id}: {type(exc).__name__}: {exc}") from exc
    out: dict[str, str] = {}
    for checkpoint in found:
        payload = checkpoint.get("payload") or {}
        for domain in payload.get("domains") or []:
            if isinstance(domain, str):
                out.setdefault(domain, str(payload.get("reason") or ""))
    return out


def plan(conn: Any, run_id: str) -> dict[str, Any]:
    """The Tier C companies of ``run_id`` that may be added to its selection. Read-only: nothing is recorded."""
    checkpoint = handoff.recorded_checkpoint(conn, run_id, strict=True)
    original = ((checkpoint or {}).get("payload") or {}).get("domains")
    if not isinstance(original, list):
        # Without a recorded selection nobody advances by tier; record one first (csg select-top).
        return _not_eligible("This run has no recorded selection to add Tier C companies to.")
    already = set(handoff.tier_c_domains(conn, run_id, strict=True))
    taken = set(original) | set(handoff.refilled_domains(conn, run_id, strict=True))
    left_out = excluded(conn, run_id)
    suppressed = db.load_suppression(conn)

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    added: list[dict[str, Any]] = []
    for row in db.get_scores(conn, run_id):                 # rank order: score, highest first
        if row.get("tier") != TIER:
            continue
        domain = row["domain"]
        entry = {"domain": domain, "score": row.get("score"), "tier": TIER}
        if domain in already:
            added.append(entry)
        elif domain in taken:
            skipped.append({**entry, "reason": "already_selected"})
        elif domain in left_out:                            # a person's decision, kept with its reason
            skipped.append({**entry, "reason": "excluded_by_person", "note": left_out[domain]})
        elif row.get("disqualified") or (row.get("metrics") or {}).get("disqualified"):
            skipped.append({**entry, "reason": "disqualified"})
        elif snapshots.lineage_missing(row):
            skipped.append({**entry, "reason": "score_lineage_missing"})
        elif domain in suppressed:
            skipped.append({**entry, "reason": "suppressed"})
        elif (company := db.get_company(conn, domain)) is None:
            skipped.append({**entry, "reason": "company_missing"})
        elif geo_scope.marked_outside(company, run_id):
            skipped.append({**entry, "reason": "out_of_region"})
        else:
            candidates.append({**entry, "name": company.name})
    return {"eligible": True, "reason": None, "run_id": run_id, "candidates": candidates,
            "skipped": skipped, "already_added": added}


def record_key(run_id: str, domains: list[str], kind: str = "extension") -> str:
    """The identity of one addition (``kind`` "extension") or exclusion ("exclusion"): the run and the exact set of
    companies, however they were listed. Asking for the same thing twice, or at the same moment from two places,
    names the same record, and the database allows one job per key (``agent_jobs.idempotency_key`` is unique)."""
    digest = hashlib.sha256("\n".join(sorted(set(domains))).encode("utf-8")).hexdigest()[:24]
    return f"tier-c-{kind}:{run_id}:{digest}"


def _selection_payload(conn: Any, run_id: str) -> Any:
    """The run's recorded selection as stored, copied so a later write could not change what is compared."""
    return copy.deepcopy(((handoff.recorded_checkpoint(conn, run_id, strict=True) or {}).get("payload")))


def apply(conn: Any, run_id: str, domains: Optional[list[str]] = None) -> dict[str, Any]:
    """Record the Tier C companies ``plan`` proposes (all of them, or only ``domains``) as added to the run's
    selection. Appends one run record; nothing else is written, searched or called.

    Safe to repeat and to run twice at once: a company already recorded is never proposed again, and the record's
    identity is the exact set of companies (``record_key``), so the same request can never make a second record.
    Safe to retry after a failure: the write is a job row and its checkpoint, a half-finished attempt is completed by
    the retry, and the result is read back before it is reported -- the recorded selection must be unchanged and
    every company must read back as added. ``added`` lists what THIS call recorded; ``already_recorded`` what an
    identical earlier or simultaneous call had already recorded."""
    wanted: Optional[list[str]] = None
    if domains is not None:
        wanted = list(dict.fromkeys(d.strip().lower() for d in domains if d and d.strip()))
        if not wanted:
            raise TierCError("No company was named: pass the domains to add, or none to add every eligible one.", 400)
    current = plan(conn, run_id)
    if not current["eligible"]:
        raise TierCError(current["reason"])
    proposed = {c["domain"]: c for c in current["candidates"]}
    recorded = {c["domain"] for c in current["already_added"]}
    if wanted is not None:
        unknown = [d for d in wanted if d not in proposed and d not in recorded]
        if unknown:
            why = {c["domain"]: c["reason"] for c in current["skipped"]}
            raise TierCError("Not eligible to be added right now: " + ", ".join(
                f"{d} ({why[d]})" if d in why else d for d in unknown), 400)
    chosen = [proposed[d] for d in (wanted if wanted is not None else proposed) if d in proposed]
    if not chosen:
        done = [d for d in (wanted or []) if d in recorded]       # asked for, and already recorded: nothing to do
        return {"run_id": run_id, "added": [], **({"already_recorded": done} if done else {})}
    record = {
        "run_id": run_id, "tier": TIER, "source": "manual", "domains": [c["domain"] for c in chosen],
        "candidates": chosen, "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    selection_before = _selection_payload(conn, run_id)
    try:
        job = jobs.record_run_checkpoint(conn, run_id, handoff.TIER_C_KEY, record,
                                         idempotency_key=record_key(run_id, record["domains"]))
    except Exception as exc:
        raise TierCError(
            f"The Tier C addition could not be recorded ({type(exc).__name__}: {exc}). Nothing else was changed and "
            "the selection is untouched; run the same command again (it never records twice), or run it without "
            "--apply first to see what is recorded now.", 503) from exc
    try:
        read_back = set(handoff.tier_c_domains(conn, run_id, strict=True))
        selection_after = _selection_payload(conn, run_id)
    except handoff.SelectionReadError as exc:
        raise TierCError(f"The addition was written but could not be read back to confirm it: {exc}. Run the command "
                         "again without --apply to see what is recorded.", 503) from exc
    if selection_after != selection_before:
        raise TierCError("The run's recorded selection changed while the addition was written; nothing was assumed. "
                         "Check the run before continuing.", 409)
    missing = [d for d in record["domains"] if d not in read_back]
    if missing:
        raise TierCError("Written, but not found when read back: " + ", ".join(missing) + ". Run the command again "
                         "(it never records twice) or without --apply to see what is recorded.", 503)
    if isinstance(job, dict) and job.get("_recorded") is False:      # an identical call had already recorded it
        return {"run_id": run_id, "added": [], "already_recorded": record["domains"]}
    return {"run_id": run_id, "added": record["domains"]}


def exclude(conn: Any, run_id: str, domains: list[str], reason: str) -> dict[str, Any]:
    """Keep these Tier C companies out of every later addition to this run, with the reason. Appends one run record
    (``EXCLUDED_KEY``); changes no selection, no addition and no score, and calls nothing.

    Only a company ``plan`` would currently propose can be excluded: one already added to the selection cannot be
    taken back by it. After the record, ``plan`` never proposes the company again -- not for ``--apply`` without
    ``--domains`` and not when it is named, so it cannot be added by accident. Same safety as ``apply``: one record
    per exact set of companies, a retry completes a half-finished write, and the result is read back."""
    wanted = list(dict.fromkeys(d.strip().lower() for d in domains if d and d.strip()))
    if not wanted:
        raise TierCError("No company was named to exclude.", 400)
    reason = (reason or "").strip()
    if not reason:
        raise TierCError("Say why: the reason is kept with the exclusion.", 400)
    current = plan(conn, run_id)
    if not current["eligible"]:
        raise TierCError(current["reason"])
    candidates = {c["domain"] for c in current["candidates"]}
    already = {c["domain"] for c in current["skipped"] if c["reason"] == "excluded_by_person"}
    refused = [d for d in wanted if d not in candidates and d not in already]
    if refused:
        why = {c["domain"]: c["reason"] for c in current["skipped"]}
        why.update({c["domain"]: "already_added" for c in current["already_added"]})
        raise TierCError("Cannot be excluded: " + ", ".join(
            f"{d} ({why.get(d, 'not a Tier C company of this run')})" for d in refused), 400)
    todo = [d for d in wanted if d in candidates]
    if not todo:
        return {"run_id": run_id, "excluded": [], "already_excluded": [d for d in wanted if d in already]}
    record = {"run_id": run_id, "tier": TIER, "source": "manual", "domains": todo, "reason": reason,
              "recorded_at": datetime.now(timezone.utc).isoformat()}
    try:
        job = jobs.record_run_checkpoint(conn, run_id, EXCLUDED_KEY, record,
                                         idempotency_key=record_key(run_id, todo, "exclusion"))
    except Exception as exc:
        raise TierCError(
            f"The exclusion could not be recorded ({type(exc).__name__}: {exc}). Nothing else was changed; run the same "
            "command again (it never records twice), or run it without --apply first to see what is recorded.",
            503) from exc
    try:
        read_back = excluded(conn, run_id)
    except handoff.SelectionReadError as exc:
        raise TierCError(f"The exclusion was written but could not be read back to confirm it: {exc}. Run the command "
                         "again without --apply to see what is recorded.", 503) from exc
    missing = [d for d in todo if d not in read_back]
    if missing:
        raise TierCError("Written, but not found when read back: " + ", ".join(missing) + ". Run the command again "
                         "(it never records twice).", 503)
    if isinstance(job, dict) and job.get("_recorded") is False:      # an identical call had already recorded it
        return {"run_id": run_id, "excluded": [], "already_excluded": todo}
    return {"run_id": run_id, "excluded": todo}
