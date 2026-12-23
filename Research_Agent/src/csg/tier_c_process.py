"""Qualify and find contacts for a run's advanced Tier C companies, then bring Outreach's cards up to date.

A Tier C company that reaches Outreach through ``csg.tier_c`` (or a run that selected "All Tier A + B + C") must go
through the same steps a Tier A/B company does: the existing qualification (``qualify.qualify_run``) and the existing
Hunter contact discovery (``contacts.discover_run``: its suitability ranking, its Hunter verdicts and its 30-day
"already searched in full" guard are all unchanged). Nothing here is a second system:

* the companies are the ones the run ADVANCED (its recorded selection plus the Tier C additions, ``handoff``): a Tier C
  company that was not advanced, was excluded by a person (``tier_c.exclude``) or is Tier D is never processed;
* the stored research, score, job findings and contacts are reused -- nothing is researched, discovered or rescored;
* only a company that still needs a step gets it (already qualified, already holding a suitable contact, or searched
  in full within 30 days: skipped), so running it again, or when a run only partly finished, spends nothing twice;
* Hunter is spent in score order and never past what the account has left (its own ``/v2/account`` answer, which is
  free) nor past ``max_searches``; when that answer cannot be read, nothing is spent. A company the budget did not
  reach stays as it was and the next run picks it up;
* no contact is invented: what is stored is what Hunter returned, with Hunter's own verdict on each address;
* the Outreach step (``sync_outreach``) only asks Outreach to re-read these companies (its import) and to add a card for
  any that has none (its "add prospects" route). Existing cards keep their stage, draft, approvals, recipients and
  history; a card with no recipient of its own is given the company's default contact in Manual Review, never approved
  and never sent.

``plan`` only reads. ``process`` is the one function that calls providers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import contacts as contacts_mod
from . import db, handoff, qualify as qualify_mod, snapshots

TIER = "C"
SYNC_TIERS = list(handoff.TIER_MODES["ABC"])          # what Outreach is asked to admit: A, B and C (never D)


class ProcessError(Exception):
    """A request that cannot be carried out as asked; ``status`` is the HTTP status an API would answer with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def advanced(conn: Any, run_id: str) -> dict[str, Any]:
    """The Tier C companies ``run_id`` advanced, best score first. Read-only.

    A company counts only when its own score row for this run says Tier C and the run's record advances it as Tier C
    (the "ABC" selection, or the Tier C additions): the tier is the one scoring assigned, never a score read as a tier."""
    adv = handoff.advancement(conn, run_id, strict=True)
    if adv is None:
        return {"eligible": False, "reason": "This run has no recorded selection, so nothing advanced.", "rows": []}
    rows = [r for r in db.get_scores(conn, run_id)
            if r.get("tier") == TIER and r["domain"] in adv and handoff.selected_tiers(adv, r["domain"]) == "ABC"]
    rows.sort(key=lambda r: -(r.get("score") or 0))
    return {"eligible": True, "reason": None, "rows": rows}


def _month_start() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def plan(conn: Any, run_id: str, domains: Optional[list[str]] = None) -> dict[str, Any]:
    """What processing would do for this run's advanced Tier C companies. Reads stored data only: no provider is called.

    Each company is ``todo`` for qualification (no stored qualification for this run) and/or contacts (no suitable
    contact stored and no full Hunter lookup in the last 30 days). ``hunter`` is the estimate: one search at the least
    and ``len(SEARCH_STEPS)`` at the most for each company that needs contacts (a search stops as soon as it finds a
    suitable person). ``domains`` narrows it; naming one that is not an advanced Tier C company of the run is an error."""
    found = advanced(conn, run_id)
    if not found["eligible"]:
        return {"eligible": False, "reason": found["reason"], "run_id": run_id, "companies": []}
    rows = found["rows"]
    if domains is not None:
        wanted = list(dict.fromkeys(d.strip().lower() for d in domains if d and d.strip()))
        if not wanted:
            raise ProcessError("No company was named: pass the domains to process, or none to process every advanced one.")
        known = {r["domain"] for r in rows}
        unknown = [d for d in wanted if d not in known]
        if unknown:
            raise ProcessError("Not an advanced Tier C company of this run: " + ", ".join(unknown)
                               + ". Nothing was processed.")
        rows = [r for r in rows if r["domain"] in set(wanted)]
    qualified = set(db.get_qualifications(conn, run_id))
    suppressed = db.load_suppression(conn)
    companies: list[dict[str, Any]] = []
    for r in rows:
        domain = r["domain"]
        entry: dict[str, Any] = {"domain": domain, "score": r.get("score"), "qualify": "done", "contacts": "done"}
        if domain in suppressed:
            entry.update(qualify="skipped", contacts="skipped", note="on the do-not-contact list")
        else:
            if snapshots.lineage_missing(r):
                entry["qualify"] = "blocked"
                entry["qualify_note"] = "the score has no recorded lineage"
            elif domain not in qualified:
                entry["qualify"] = "todo"
            if not db.has_acceptable_contact(conn, domain):
                recent = contacts_mod.completed_lookup(conn, domain)
                if recent:
                    entry["contacts"] = "searched"
                    entry["contacts_note"] = f"Hunter was searched in full on {recent[:10]} and found no suitable contact"
                else:
                    entry["contacts"] = "todo"
        entry["discovery"] = contacts_mod.assess_contacts(db.get_contacts(conn, domain))["discovery_status"]
        companies.append(entry)
    need_qualify = [c for c in companies if c["qualify"] == "todo"]
    need_contacts = [c for c in companies if c["contacts"] == "todo"]
    try:
        month = db.hunter_search_count_since(conn, _month_start())
    except Exception:                                       # advice only
        month = None
    return {
        "eligible": True, "reason": None, "run_id": run_id, "companies": companies,
        "gemini_qualifications": len(need_qualify),
        "hunter": {"companies": len(need_contacts), "searches_min": len(need_contacts),
                   "searches_max": len(need_contacts) * len(contacts_mod.SEARCH_STEPS),
                   "recorded_this_calendar_month": month},
    }


def _reason(conn: Any, domain: str, outcome: Optional[dict[str, Any]]) -> str:
    """Why a company is where it is, in words a person can act on (what discovery already says, nothing new)."""
    status = (outcome or {}).get("status")
    if status in ("failed", "not_attempted"):
        return (outcome or {}).get("reason") or "the contact search did not run"
    return contacts_mod.discovery_summary(conn, domain, db.get_contacts(conn, domain))["next_action"]


async def process(
    conn: Any, run_id: str, *, domains: Optional[list[str]] = None, max_searches: Optional[int] = None,
    ensure_owned: Optional[Callable[[], None]] = None,
) -> dict[str, Any]:
    """Qualify and look up contacts for what ``plan`` says still needs it. The only step here that calls providers
    (Gemini through ``qualify_run``, Hunter through ``discover_run``).

    Qualification and contacts are independent, as they are for Tier A/B: a qualification that fails does not stop the
    contact search and the other way round. Failures are reported per step and never raised, and a company left
    without a suitable contact is not an error: it keeps its place in Outreach's Manual Review with the reason."""
    current = plan(conn, run_id, domains)
    if not current["eligible"]:
        raise ProcessError(current["reason"], 409)
    todo_q = [c["domain"] for c in current["companies"] if c["qualify"] == "todo"]
    todo_c = [c["domain"] for c in current["companies"] if c["contacts"] == "todo"]       # best score first
    result: dict[str, Any] = {"run_id": run_id, "qualify": {"skipped": "nothing to qualify"},
                              "contacts": {"skipped": "no company needs a contact search"}}

    if todo_q:
        try:
            result["qualify"] = await qualify_mod.qualify_run(
                conn, run_id, tiers=[TIER], domains=todo_q, ensure_owned=ensure_owned)
        except qualify_mod.QualificationError as exc:
            result["qualify"] = {"error": str(exc)}

    if todo_c:
        quota = contacts_mod.account_quota()
        remaining = (quota or {}).get("searches_remaining")
        if not isinstance(remaining, (int, float)):
            result["contacts"] = {"skipped": "Hunter's remaining credits could not be read, so nothing was spent; "
                                             "run it again once Hunter answers"}
        elif remaining <= 0:
            result["contacts"] = {"skipped": "Hunter has no searches left on the account"
                                             + (f" (resets {quota['reset_date']})" if quota.get("reset_date") else "")}
        else:
            ceiling = int(remaining) if max_searches is None else max(0, min(int(remaining), int(max_searches)))
            if ceiling == 0:
                result["contacts"] = {"skipped": "--max-searches is 0, so nothing was spent"}
            else:
                try:
                    result["contacts"] = await contacts_mod.discover_run(
                        conn, todo_c, ensure_owned=ensure_owned, quota={"searches_remaining": ceiling})
                except contacts_mod.ContactDiscoveryError as exc:
                    result["contacts"] = {"error": str(exc)}
                result["contacts"]["hunter_account_remaining_before"] = int(remaining)
                result["contacts"]["hunter_ceiling"] = ceiling

    outcomes = (result["contacts"] or {}).get("outcomes") or {}
    result["companies"] = {}
    for c in current["companies"]:
        d = c["domain"]
        held = contacts_mod.assess_contacts(db.get_contacts(conn, d))
        result["companies"][d] = {
            "discovery_status": held["discovery_status"], "suitable_contacts": held["suitable_count"],
            "verified_contacts": held["verified_count"],
            "qualified": d in db.get_qualifications(conn, run_id),
            "reason": None if held["discovery_status"] == "verified_suitable" else _reason(conn, d, outcomes.get(d)),
        }
    return result


def sync_outreach(conn: Any, cfg: Any, run_id: str, domains: list[str]) -> dict[str, Any]:
    """Ask Outreach to re-read these advanced Tier C companies and to add a card for any that has none.

    1. ``POST /import``: Outreach refreshes its cached prospect (contacts, qualification) and every UNSENT card follows:
       a card with no recipient of its own gets the company's default contact (stays in Manual Review); a card whose
       recipient is still one of the company's usable contacts keeps it, so a person's choice and each campaign's own
       recipient are never replaced; nothing is approved and nothing is sent.
    2. ``POST /campaigns/{id}/prospects`` in the run's own campaign (the one the run is already using -- a manual "New
       campaign" included, resolved like the automatic hand-off; the deterministic hand-off campaign only when the run
       has none): a company with no card there gets a Manual Review card; one that has a card is left exactly as it is.
    Safe to repeat and to retry after a failure (see the note at the import). Outreach is reached only through its HTTP routes, like the run hand-off. Skipped (not failed) without
    ``OUTREACH_API_BASE``; a failure is reported and changes nothing here."""
    from .discover import _handoff_campaign_id
    from .outreach_client import OutreachClient, OutreachClientError

    base = getattr(cfg, "outreach_api_base", None)
    if not base:
        return {"skipped": "OUTREACH_API_BASE is not set, so Outreach was not asked to refresh these companies"}
    if not domains:
        return {"skipped": "no company to refresh"}
    client = OutreachClient(base)
    stage = "import"
    try:
        # No idempotency key on purpose: Outreach answers a repeated key with the EARLIER job, a failed one included,
        # so a retry after a failure could never run again. The refresh is safe to repeat (a card that follows a
        # contact already does, and a second pass changes nothing), which is what makes a plain retry correct.
        imported = client.import_prospects(run_id, tiers=SYNC_TIERS, domains=list(domains))
        stage = "campaign"
        # Target the campaign the run is ALREADY using (a manual "New campaign" uses a name-based id, different from the
        # deterministic hand-off id), so Tier C cards are never added to an empty deterministic twin while the run's real
        # cards live elsewhere. Fall back to the deterministic id only when the run has no campaign yet.
        resolve = getattr(client, "run_campaign_id", None)
        campaign_id = (resolve(run_id) if callable(resolve) else None) or _handoff_campaign_id(run_id)
        added = client.add_prospects(campaign_id, domains=list(domains), tiers=SYNC_TIERS)
        return {"imported": imported.get("imported", 0), "campaign_id": added.get("campaign_id"),
                "added": [r.get("domain") for r in added.get("added") or []],
                "awaiting_contact": added.get("awaiting_contact") or [],
                "already_in_campaign": [r.get("domain")
                                        for r in added.get("already_in_campaign") or []],
                "not_eligible": added.get("not_eligible") or [], "engaged_elsewhere": added.get("engaged_elsewhere") or []}
    except OutreachClientError as exc:
        return {"error": str(exc), "stage": stage, "retryable": exc.retryable}
    finally:
        client.close()
