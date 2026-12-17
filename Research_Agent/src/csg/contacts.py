"""Contact discovery via Hunter.io's Domain Search API.

Free tier is a hard 25 searches/MONTH (confirmed against a live account) --
one call per domain, not per contact, so this is the tightest quota anywhere
in the pipeline. A domain is looked up at most once ever (see db.has_contacts)
unless --force is passed. There is no retry-on-quota-exhaustion here the way
qualify.py retries transient errors: a monthly quota is not worth backing off
for within a single run, so a 429 fails immediately with Hunter's own message.

The search widens until it has a *suitable* person with an address that can be written to (see
``find_contacts`` and ``contact_relevance``): senior HR/recruiting people first, then HR/recruiting people at any
level, then anyone Hunter holds. A Benefits Manager with a valid address does not end the search: a successful Hunter call is
not a successful discovery. A company is never dropped only because it has no senior contact.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import httpx

from .contact_relevance import classify, has_acceptable
from .recipients import has_usable, usable
from .usage_tracker import track
from .research_assessment_generation import refresh_company_assessment_safely

if TYPE_CHECKING:
    from .db import SupabaseConn

BASE_URL = "https://api.hunter.io/v2/domain-search"
DEPARTMENT = "hr"
SENIORITY = "senior,executive"
DEFAULT_LIMIT = 10          # one Hunter search returns up to this many people; a search costs one credit either way
# Widened in this order, stopping at the first that yields a usable address.
SEARCH_STEPS: tuple[tuple[Optional[str], Optional[str]], ...] = (
    (DEPARTMENT, SENIORITY),     # senior HR / recruiting / talent decision-makers
    (DEPARTMENT, None),          # anyone in HR / recruiting at any level (recruiters, recruiting managers, TA leads)
    (None, None),                # anyone, whatever their level or department
)


# A company whose whole search (every step of SEARCH_STEPS) already ran and left nothing usable is not
# searched again for this long unless the person forces it: the same question would spend up to three more of
# Hunter's 25 monthly searches for the same answer.
RECENT_LOOKUP_DAYS = 30

# How many Hunter searches (HTTP requests) the lookups under this context made; see ``discover_run``.
_SEARCH_COUNT: contextvars.ContextVar[Optional[list[int]]] = contextvars.ContextVar("hunter_search_count", default=None)
# Searches this context may still spend (set from Hunter's own remaining credits); None means no ceiling of its own.
_BUDGET: contextvars.ContextVar[Optional[list[int]]] = contextvars.ContextVar("hunter_search_budget", default=None)


# Searches that follow one another this closely are one lookup (the steps of ``find_contacts`` run back to back).
LOOKUP_GAP_SECONDS = 180


def _lookups(stamps: list[str], steps: Optional[dict[str, int]] = None) -> list[list[tuple[datetime, Optional[int]]]]:
    """Group searches into lookups: calls made back to back are one lookup. Each call carries its step of the
    ladder when it was recorded (``steps`` maps its timestamp to it), else None."""
    calls: list[tuple[datetime, Optional[int]]] = []
    for stamp in stamps:
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        calls.append((when if when.tzinfo else when.replace(tzinfo=timezone.utc), (steps or {}).get(str(stamp))))
    groups: list[list[tuple[datetime, Optional[int]]]] = []
    for call in sorted(calls, key=lambda c: c[0]):
        if groups and (call[0] - groups[-1][-1][0]).total_seconds() <= LOOKUP_GAP_SECONDS:
            groups[-1].append(call)
        else:
            groups.append([call])
    return groups


def _is_full(group: list[tuple[datetime, Optional[int]]]) -> bool:
    """A lookup is full when its widest step ran (known from the step each call recorded), or, for searches recorded
    before steps were, when it made as many calls as there are steps."""
    return any(step == len(SEARCH_STEPS) for _, step in group) or len(group) >= len(SEARCH_STEPS)


def completed_lookup(conn: "SupabaseConn", domain: str, *, days: int = RECENT_LOOKUP_DAYS) -> Optional[str]:
    """When ``domain`` was last searched in full, if that was within ``days``; otherwise None.

    "In full" means one lookup ran every step of ``SEARCH_STEPS`` back to back. Separate searches that merely
    add up to that many calls are not a full lookup: three one-step lookups that each found people (whose
    contacts were deleted later), or two-step lookups made before a third step existed, leave the widest search
    never run. A lookup that stopped early because it found someone is not counted either, and neither is one
    that failed part-way. Any failure to read the history answers None (the search is allowed): this guard
    saves quota, it never withholds a contact."""
    from . import db

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        searches = db.hunter_searches_since(conn, domain, since)
    except Exception:  # whatever the reason the history cannot be read, the search is allowed
        return None
    try:
        steps = db.hunter_search_steps_since(conn, domain, since)
    except Exception:  # steps are an extra; without them the call count decides
        steps = {}
    full = [group for group in _lookups(searches, steps) if _is_full(group)]
    return full[-1][-1][0].isoformat() if full else None


EMAIL_FINDER_URL = "https://api.hunter.io/v2/email-finder"


async def find_person_email(domain: str, first_name: str, last_name: str) -> Optional[dict[str, Any]]:
    """Hunter's Email Finder for one named person: the address Hunter believes is theirs, with Hunter's own
    verdict on it. Returns None when Hunter has no address. Only a result Hunter itself verified as ``valid`` is
    ever returned for use: an accept-all, unknown or unverified answer is a pattern guess and is refused here.
    Costs one credit when an address is found; uses the same key and the same budget as a domain search."""
    api_key = _api_key()
    if (budget := _BUDGET.get()) is not None:
        if budget[0] <= 0:
            raise ContactDiscoveryError("the Hunter search budget set for this lookup is used up", error_kind="quota_exhausted")
        budget[0] -= 1
    with track("hunter", "email_finder", domain=domain) as u:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(EMAIL_FINDER_URL, params={
                "domain": domain, "first_name": first_name, "last_name": last_name, "api_key": api_key})
        if resp.status_code == 429:
            u.mark_failure(status_code=429, error_kind="quota_exhausted")
            raise ContactDiscoveryError(f"Hunter.io rate/quota limit hit for {domain}", error_kind="quota_exhausted")
        if resp.status_code == 404:
            u.status_code = 404
            return None
        resp.raise_for_status()
        u.status_code = resp.status_code
        data = (resp.json() or {}).get("data") or {}
    email = data.get("email")
    status = str((data.get("verification") or {}).get("status") or "").lower()
    if not email or status != "valid":
        return {"email": None, "refused": f"Hunter's verdict was {status or 'none'}" if email else "Hunter has no address",
                "score": data.get("score")}
    return {"email": email, "first_name": data.get("first_name") or first_name,
            "last_name": data.get("last_name") or last_name, "position": data.get("position"),
            "linkedin_url": data.get("linkedin_url") or data.get("linkedin"), "confidence": data.get("score"),
            "verification": "valid", "seniority": data.get("seniority"), "department": data.get("department")}


def account_quota(timeout: float = 15.0) -> Optional[dict[str, Any]]:
    """What Hunter says is left on the configured account (its free ``/v2/account`` endpoint, which spends nothing),
    or None when it cannot be read. ``searches_remaining`` is in credits."""
    try:
        key = _api_key()
        data = httpx.get("https://api.hunter.io/v2/account", params={"api_key": key}, timeout=timeout).json()["data"]
        searches = (data.get("requests") or {}).get("searches") or {}
        return {"plan": data.get("plan_name"), "reset_date": data.get("reset_date"),
                "searches_used": searches.get("used"), "searches_available": searches.get("available"),
                "searches_remaining": searches.get("remaining")}
    except Exception:  # the check is advice; a failure never blocks and never reveals the key
        return None


class ContactDiscoveryError(RuntimeError):
    def __init__(self, message: str, *, error_kind: Optional[str] = None) -> None:
        super().__init__(message)
        self.error_kind = error_kind


def _api_key() -> str:
    key = os.environ.get("HUNTER_API_KEY")
    if not key:
        raise ContactDiscoveryError(
            "HUNTER_API_KEY is not set. Add it to .env (see .env.example) before running "
            "`csg contacts`."
        )
    return key




def _parse_emails(data: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in data.get("data", {}).get("emails", []) or []:
        if not isinstance(e, dict) or not e.get("value"):
            continue
        out.append({
            "email": e["value"],
            "first_name": e.get("first_name"),
            "last_name": e.get("last_name"),
            "position": e.get("position") or e.get("position_raw"),
            "seniority": e.get("seniority"),
            "department": e.get("department"),
            "linkedin_url": e.get("linkedin"),
            "confidence": e.get("confidence"),
            "verification": (e.get("verification") or {}).get("status"),
        })
    return out

async def _search(domain: str, api_key: str, limit: int, department: Optional[str], seniority: Optional[str]) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"domain": domain, "api_key": api_key, "limit": limit}
    if department:
        params["department"] = department
    if seniority:
        params["seniority"] = seniority
    with track("hunter", "domain_search", domain=domain) as u:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(BASE_URL, params=params)
        if resp.status_code == 429:
            # Hunter's free tier is a hard 25/month, not a per-minute window --
            # a 429 here means "exhausted for the month," not "back off and
            # retry," so this is tagged quota_exhausted rather than
            # rate_limited (contrast with per-minute 429s from other providers).
            u.mark_failure(status_code=429, error_kind="quota_exhausted")
            raise ContactDiscoveryError(
                f"Hunter.io rate/quota limit hit for {domain}: {resp.json().get('errors', resp.text)}",
                error_kind="quota_exhausted",
            )
        resp.raise_for_status()
        u.status_code = resp.status_code
        if (department, seniority) in SEARCH_STEPS:
            # which step of the ladder this was, so a lookup resumed part-way still counts as complete when its
            # widest step ran (api_usage carries it in error_details; no schema change)
            u.error_details = {"lookup_step": SEARCH_STEPS.index((department, seniority)) + 1}
        return _parse_emails(resp.json())


async def find_contacts(domain: str, limit: int = DEFAULT_LIMIT, *, start_step: int = 0) -> list[dict[str, Any]]:
    """One to three Hunter.io Domain Search calls for `domain`. Raises
    ContactDiscoveryError on missing key; raises httpx errors as-is on
    network/HTTP failure so the caller sees exactly what Hunter reported
    (rate limit, invalid key, etc).

    The search widens (``SEARCH_STEPS``) until a *suitable* person with a usable address is found (an
    unrelated role such as Benefits Manager does not stop it). ``start_step`` skips steps already known to
    have returned nothing for this company.
    Hunter's filters are strict: department=hr misses companies where hiring
    is run by whoever runs the place (seen live for peregrine.io: 10
    executives on file, 0 tagged department=hr), and a seniority filter hides
    everyone Hunter did not rank as senior, or did not rank at all. Each extra
    step is another Hunter search, spent only on a company the narrower steps
    could not answer. Everything returned along the way is kept, once per
    address; no address is ever built or guessed.
    """
    api_key = _api_key()
    found: dict[str, dict[str, Any]] = {}
    try:
        for department, seniority in SEARCH_STEPS[max(start_step, 0):]:
            if (budget := _BUDGET.get()) is not None and budget[0] <= 0:
                raise ContactDiscoveryError("the Hunter search budget set for this lookup is used up",
                                            error_kind="quota_exhausted")
            if (counter := _SEARCH_COUNT.get()) is not None:
                counter[0] += 1       # every request is one of Hunter's monthly searches
            if budget is not None:
                budget[0] -= 1
            for contact in await _search(domain, api_key, limit, department, seniority):
                found.setdefault(contact["email"].lower(), contact)
            if has_acceptable(found.values()):
                break
    except Exception as exc:
        # What the earlier steps already returned was paid for: the caller keeps it (``discover_run``).
        exc.partial_contacts = list(found.values())  # type: ignore[attr-defined]
        raise
    return list(found.values())


async def discover_run(
    conn: "SupabaseConn",
    domains: list[str],
    limit_per_domain: int = DEFAULT_LIMIT,
    force: bool = False,
    on_progress: Optional[Any] = None,
    checkpoint_load: Optional[Any] = None,
    checkpoint_save: Optional[Any] = None,
    ensure_owned: Optional[Any] = None,
    quota: Optional[dict[str, Any]] = None,
    start_steps: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Look up contacts for each domain that has no *suitable* contact stored
    (unless `force`). Serial by design -- Hunter's monthly quota is too tight
    to parallelize, and a burst adds no value when the cap is 25/month.

    ``quota`` is Hunter's own account answer (``account_quota``): its remaining searches become this run's
    ceiling, so a run never spends more than the account has. ``start_steps`` maps a domain to the first
    ``SEARCH_STEPS`` index still worth asking (steps before it are known to have returned nothing).

    Returns {"found": n, "skipped": n, "errors": n, "error_details": {domain: str},
    "contacts_saved": n, "outcomes": {domain: {"status", "discovery_status", "reason"?, "contacts_saved"?}},
    "verified"/"manual_verification"/"no_suitable": companies by result}.
    ``found`` counts lookups that completed, with or without a contact. Each outcome's ``discovery_status`` is the
    honest answer, because a Hunter call that succeeds is not a contact found: ``verified_suitable`` (a suitable
    person with a Hunter-confirmed address), ``suitable_unverified`` (suitable, address not confirmed: a person
    must approve it), ``unsuitable_only`` (people were found, none fit recruiting) or ``none_found``.
    ``outcomes`` also says which: ``found``, ``none_found`` (Hunter answered with no contact), ``failed``
    (the lookup itself did not complete -- quota, key, HTTP or network), ``skipped``
    (already has contacts, or a finished earlier lookup) or ``not_attempted`` (stopped
    after a quota error). A lookup that is empty or fails only says that no contact
    is known yet: it never changes a company's qualification or its place in a run's
    Top-N selection, and never invents a recipient. Stops immediately (does not
    attempt remaining domains) on the first quota/rate-limit error, since that error
    will repeat for every subsequent domain in the same run.
    """
    from . import db

    pending = domains if force else [d for d in domains if not db.has_acceptable_contact(conn, d)]
    # Searched in full recently and nothing usable came back: the answer would not change, so no more of
    # Hunter's monthly searches are spent on it (``force`` asks again).
    recent: dict[str, str] = {}
    if not force:
        recent = {d: when for d in pending if (when := completed_lookup(conn, d))}
        pending = [d for d in pending if d not in recent]
    searches = [0]
    _SEARCH_COUNT.set(searches)
    remaining = (quota or {}).get("searches_remaining")
    _BUDGET.set([int(remaining)] if isinstance(remaining, (int, float)) else None)
    stats: dict[str, Any] = {
        "found": 0, "skipped": len(domains) - len(pending), "errors": 0,
        "error_details": {}, "contacts_saved": 0, "outcomes": {}, "hunter_searches": 0,
        "recently_searched": sorted(recent),
        "verified": 0, "manual_verification": 0, "no_suitable": 0,
        "hunter_credits_before": remaining,
    }
    outcomes: dict[str, dict[str, Any]] = stats["outcomes"]
    for domain in domains:
        if domain in recent:
            held = assess_contacts(db.get_contacts(conn, domain))
            outcomes[domain] = {
                "status": "none_found", "discovery_status": held["discovery_status"],
                "reason": f"Hunter was already searched for this company in full (every step, one lookup) on "
                          f"{recent[domain][:10]} and no suitable contact came back; it is not searched again for "
                          f"{RECENT_LOOKUP_DAYS} days unless forced"}
            _count(stats, held["discovery_status"])
        elif domain not in pending:
            held = assess_contacts(db.get_contacts(conn, domain))
            outcomes[domain] = {"status": "skipped", "discovery_status": held["discovery_status"], **held,
                                "reason": "a suitable contact is already stored for this company"}
            _count(stats, held["discovery_status"])
    for domain in pending:
        outcomes[domain] = {"status": "not_attempted", "reason": "the lookup did not run for this company"}

    for i, domain in enumerate(pending):
        if ensure_owned:
            ensure_owned()
        checkpoint_key = f"contacts:{domain}"
        checkpoint = checkpoint_load(checkpoint_key) if checkpoint_load else None
        if checkpoint and checkpoint.get("status") in ("done", "failed"):
            saved = checkpoint.get("payload") or {}
            if checkpoint.get("status") == "done":
                stats["skipped"] += 1
                outcomes[domain] = (
                    {"status": "skipped", "reason": "already looked up earlier in this run",
                     "contacts_saved": saved.get("contacts_saved", 0)}
                    if saved.get("contacts_saved") and saved.get("usable", True) else
                    {"status": "none_found", "reason": "an earlier lookup in this run found no contacts"})
            else:
                stats["errors"] += 1
                reason = saved.get("reason", "previous contact search failed")
                stats["error_details"][domain] = reason
                outcomes[domain] = {"status": "failed", "reason": reason}
                if saved.get("error_kind") == "quota_exhausted" or "quota" in reason.lower():
                    if on_progress:
                        on_progress(i + 1, len(pending), domain)
                    break
            if on_progress:
                on_progress(i + 1, len(pending), domain)
            continue
        if checkpoint and checkpoint.get("status") == "started":
            reason = "contact search was interrupted; not replayed to avoid a duplicate provider charge"
            if checkpoint_save and not checkpoint_save(checkpoint_key, "failed", {"reason": reason}):
                raise asyncio.CancelledError()
            stats["errors"] += 1
            stats["error_details"][domain] = reason
            outcomes[domain] = {"status": "failed", "reason": reason}
            if on_progress:
                on_progress(i + 1, len(pending), domain)
            continue
        if checkpoint_save and not checkpoint_save(checkpoint_key, "started", {}):
            raise asyncio.CancelledError()
        try:
            used_before = searches[0]
            first_step = (start_steps or {}).get(domain, 0)
            contacts = await find_contacts(domain, limit=limit_per_domain, **({"start_step": first_step} if first_step else {}))
            if ensure_owned:
                ensure_owned()
            n = db.save_contacts(conn, domain, contacts, source="hunter")
            conn.commit()
            verdict = assess_contacts(contacts)
            reachable = has_usable(contacts)
            if checkpoint_save and not checkpoint_save(
                checkpoint_key, "done", {"contacts_saved": n, "result_count": len(contacts),
                                         "discovery_status": verdict["discovery_status"],
                                         "searches": searches[0] - used_before,
                                         **({"usable": False} if n and not reachable else {})},
            ):
                raise asyncio.CancelledError()
            stats["found"] += 1
            stats["contacts_saved"] += n
            _count(stats, verdict["discovery_status"])
            outcomes[domain] = {**verdict, "contacts_saved": n, "searches": searches[0] - used_before, **(
                {"status": "found"} if verdict["suitable"] else
                {"status": "none_found",
                 "reason": "people were found but none is suitable for recruiting (benefits, payroll, engineering ...)"
                 } if n and reachable else
                {"status": "none_found",
                 "reason": "no contacts with a usable email address (every one returned is invalid)"} if n else
                {"status": "none_found", "reason": "Hunter returned no contacts for this domain"})}
        except ContactDiscoveryError as exc:
            stats["contacts_saved"] += _keep_partial(conn, domain, exc)
            stats["errors"] += 1
            stats["error_details"][domain] = str(exc)
            outcomes[domain] = {"status": "failed", "reason": str(exc)}
            if checkpoint_save and not checkpoint_save(checkpoint_key, "failed", {
                "reason": str(exc), "error_kind": exc.error_kind,
            }):
                raise asyncio.CancelledError()
            if on_progress:
                on_progress(i + 1, len(pending), domain)
            break  # quota errors won't clear mid-run; stop burning attempts
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            # A lookup that cannot complete (an HTTP error, or no answer at all: connect
            # failure, timeout) is that company's contact state, not a failure of the run:
            # the company keeps its selection and qualification and is handed over as
            # awaiting a contact. The text names the failure only; never the request URL,
            # which carries the key.
            stats["contacts_saved"] += _keep_partial(conn, domain, exc)
            stats["errors"] += 1
            stats["error_details"][domain] = (
                f"HTTP {exc.response.status_code}: {exc.response.text[:200]}"
                if isinstance(exc, httpx.HTTPStatusError)
                else f"{type(exc).__name__}: Hunter.io could not be reached")
            outcomes[domain] = {"status": "failed", "reason": stats["error_details"][domain]}
            if checkpoint_save and not checkpoint_save(
                checkpoint_key, "failed", {"reason": stats["error_details"][domain]},
            ):
                raise asyncio.CancelledError()
        except Exception as exc:
            if checkpoint_save and not checkpoint_save(
                checkpoint_key, "failed", {"reason": f"{type(exc).__name__}: {exc}"},
            ):
                raise asyncio.CancelledError() from exc
            raise
        if on_progress:
            on_progress(i + 1, len(pending), domain)

    for domain in domains:
        if ensure_owned:
            ensure_owned()
        refresh_company_assessment_safely(conn, domain)

    stats["hunter_searches"] = searches[0]
    return stats


def assess_contacts(contacts: Any) -> dict[str, Any]:
    """What a company's contacts amount to: the honest outcome of discovery, never just 'Hunter answered'."""
    rows = [c for c in (contacts or []) if isinstance(c, dict)]
    usable_rows = [c for c in rows if usable(c)]
    suitable = [c for c in usable_rows if classify(c).suitable]
    verified = [c for c in suitable if str(c.get("verification") or "").lower() == "valid"]
    if verified:
        status = "verified_suitable"
    elif suitable:
        status = "suitable_unverified"
    elif usable_rows and all(classify(x).category == "unknown" for x in usable_rows):
        status = "roles_unknown"
    elif usable_rows:
        status = "unsuitable_only"
    else:
        status = "none_found"
    pool = verified or suitable or usable_rows
    best = max(pool, key=lambda c: (classify(c).score, str(c.get("verification") or "").lower() == "valid")) if pool else None
    return {"discovery_status": status, "suitable": bool(suitable), "suitable_count": len(suitable),
            "verified_count": len(verified), "contact_count": len(rows),
            **({"best": {"name": " ".join(x for x in (best.get("first_name"), best.get("last_name")) if x) or None,
                         "position": best.get("position"), "verification": best.get("verification")}}
               if best else {})}


def _count(stats: dict[str, Any], status: str) -> None:
    if status == "verified_suitable":
        stats["verified"] += 1
    elif status == "suitable_unverified":
        stats["manual_verification"] += 1
    else:
        stats["no_suitable"] += 1


def discovery_summary(conn: "SupabaseConn", domain: str, contacts: Any) -> dict[str, Any]:
    """Where contact discovery stands for one company, for a person to read: what the stored contacts amount to,
    whether Hunter was searched, and what to do next. Read from stored data only; spends nothing."""
    from . import db

    verdict = assess_contacts(contacts)
    since = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    try:
        stamps = db.hunter_searches_since(conn, domain, since)
    except Exception:
        stamps = []
    full = completed_lookup(conn, domain)
    status = verdict["discovery_status"]
    if status == "verified_suitable":
        action = "A suitable contact with a Hunter-confirmed address is on file."
    elif status == "suitable_unverified":
        action = "A suitable contact is on file, but the address is not confirmed: a person must approve it before it is sent."
    elif status == "unsuitable_only":
        action = ("People are on file but none is suitable for recruiting. Hunter was already searched in full: add a "
                  "contact another way." if full else
                  "People are on file but none is suitable for recruiting. Search again for more (uses Hunter credits).")
    elif full:
        action = f"Hunter holds no people for this company (searched in full {full[:10]}). Find a contact another way."
    elif stamps:
        action = (f"Hunter returned nothing in {len(stamps)} search(es) so far, and no complete lookup (every step "
                  "in one go) is on record. Searching again uses credits; or find a contact another way.")
    else:
        action = "No contact search has run for this company yet."
    return {**verdict, "searches_90d": len(stamps), "last_searched_at": stamps[0] if stamps else None,
            "full_lookup_at": full, "next_action": action}


def _keep_partial(conn: "SupabaseConn", domain: str, exc: BaseException) -> int:
    """Store what the steps before a failed one returned: those searches were paid for, and a later lookup
    should not have to buy them again. Returns how many contacts were stored; never raises."""
    partial = getattr(exc, "partial_contacts", None)
    if not partial:
        return 0
    from . import db
    try:
        saved = db.save_contacts(conn, domain, partial, source="hunter")
        conn.commit()
        return saved
    except Exception:  # the failure being reported is the lookup's, not this
        return 0
