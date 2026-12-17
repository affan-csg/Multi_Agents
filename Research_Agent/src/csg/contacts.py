"""Contact discovery via Hunter.io's Domain Search API.

Free tier is a hard 25 searches/MONTH (confirmed against a live account) --
one call per domain, not per contact, so this is the tightest quota anywhere
in the pipeline. A domain is looked up at most once ever (see db.has_contacts)
unless --force is passed. There is no retry-on-quota-exhaustion here the way
qualify.py retries transient errors: a monthly quota is not worth backing off
for within a single run, so a 429 fails immediately with Hunter's own message.

The search widens until it has an address that can be written to (see
``find_contacts``): senior HR/recruiting people first, then any senior person,
then anyone Hunter holds. A company is never dropped only because it has no
senior contact.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import httpx

from .recipients import has_usable
from .usage_tracker import track
from .research_assessment_generation import refresh_company_assessment_safely

if TYPE_CHECKING:
    from .db import SupabaseConn

BASE_URL = "https://api.hunter.io/v2/domain-search"
DEPARTMENT = "hr"
SENIORITY = "senior,executive"
DEFAULT_LIMIT = 5
# Widened in this order, stopping at the first that yields a usable address.
SEARCH_STEPS: tuple[tuple[Optional[str], Optional[str]], ...] = (
    (DEPARTMENT, SENIORITY),     # senior HR / recruiting / talent decision-makers
    (None, SENIORITY),           # any senior decision-maker
    (None, None),                # anyone, whatever their level or department
)


# A company whose whole search (every step of SEARCH_STEPS) already ran and left nothing usable is not
# searched again for this long unless the person forces it: the same question would spend up to three more of
# Hunter's 25 monthly searches for the same answer.
RECENT_LOOKUP_DAYS = 30

# How many Hunter searches (HTTP requests) the lookups under this context made; see ``discover_run``.
_SEARCH_COUNT: contextvars.ContextVar[Optional[list[int]]] = contextvars.ContextVar("hunter_search_count", default=None)


def completed_lookup(conn: "SupabaseConn", domain: str, *, days: int = RECENT_LOOKUP_DAYS) -> Optional[str]:
    """When ``domain`` was last searched in full, if that was within ``days``; otherwise None.

    "In full" means a successful Hunter search for every step of ``SEARCH_STEPS`` is on record: a lookup
    that stopped early because it found a usable address stored that address, and one that failed
    part-way is not counted, so neither is mistaken for "nothing there". Any failure to read the history
    answers None (the search is allowed): this guard saves quota, it never withholds a contact."""
    from . import db

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        searches = db.hunter_searches_since(conn, domain, since)
    except Exception:  # whatever the reason the history cannot be read, the search is allowed
        return None
    return searches[0] if len(searches) >= len(SEARCH_STEPS) else None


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
        return _parse_emails(resp.json())


async def find_contacts(domain: str, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """One to three Hunter.io Domain Search calls for `domain`. Raises
    ContactDiscoveryError on missing key; raises httpx errors as-is on
    network/HTTP failure so the caller sees exactly what Hunter reported
    (rate limit, invalid key, etc).

    The search widens (``SEARCH_STEPS``) until a usable address is found.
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
        for department, seniority in SEARCH_STEPS:
            if (counter := _SEARCH_COUNT.get()) is not None:
                counter[0] += 1       # every request is one of Hunter's monthly searches
            for contact in await _search(domain, api_key, limit, department, seniority):
                found.setdefault(contact["email"].lower(), contact)
            if has_usable(found.values()):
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
) -> dict[str, Any]:
    """Look up contacts for each domain not already in the `contacts` table
    (unless `force`). Serial by design -- Hunter's monthly quota is too tight
    to parallelize, and a burst adds no value when the cap is 25/month.

    Returns {"found": n, "skipped": n, "errors": n, "error_details": {domain: str},
    "contacts_saved": n, "outcomes": {domain: {"status", "reason"?, "contacts_saved"?}}}.
    ``found`` counts lookups that completed, with or without a contact; ``outcomes``
    says which: ``found``, ``none_found`` (Hunter answered with no contact), ``failed``
    (the lookup itself did not complete -- quota, key, HTTP or network), ``skipped``
    (already has contacts, or a finished earlier lookup) or ``not_attempted`` (stopped
    after a quota error). A lookup that is empty or fails only says that no contact
    is known yet: it never changes a company's qualification or its place in a run's
    Top-N selection, and never invents a recipient. Stops immediately (does not
    attempt remaining domains) on the first quota/rate-limit error, since that error
    will repeat for every subsequent domain in the same run.
    """
    from . import db

    pending = domains if force else [d for d in domains if not db.has_contacts(conn, d)]
    # Searched in full recently and nothing usable came back: the answer would not change, so no more of
    # Hunter's monthly searches are spent on it (``force`` asks again).
    recent: dict[str, str] = {}
    if not force:
        recent = {d: when for d in pending if (when := completed_lookup(conn, d))}
        pending = [d for d in pending if d not in recent]
    searches = [0]
    _SEARCH_COUNT.set(searches)
    stats: dict[str, Any] = {
        "found": 0, "skipped": len(domains) - len(pending), "errors": 0,
        "error_details": {}, "contacts_saved": 0, "outcomes": {}, "hunter_searches": 0,
        "recently_searched": sorted(recent),
    }
    outcomes: dict[str, dict[str, Any]] = stats["outcomes"]
    for domain in domains:
        if domain in recent:
            outcomes[domain] = {
                "status": "none_found",
                "reason": f"Hunter was already searched for this company in full on {recent[domain][:10]} and had no "
                          f"address that can be used; it is not searched again for {RECENT_LOOKUP_DAYS} days unless forced"}
        elif domain not in pending:
            outcomes[domain] = {"status": "skipped", "reason": "contacts are already stored for this company"}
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
            contacts = await find_contacts(domain, limit=limit_per_domain)
            if ensure_owned:
                ensure_owned()
            n = db.save_contacts(conn, domain, contacts, source="hunter")
            conn.commit()
            reachable = has_usable(contacts)
            if checkpoint_save and not checkpoint_save(
                checkpoint_key, "done", {"contacts_saved": n, "result_count": len(contacts),
                                         **({"usable": False} if n and not reachable else {})},
            ):
                raise asyncio.CancelledError()
            stats["found"] += 1
            stats["contacts_saved"] += n
            outcomes[domain] = (
                {"status": "found", "contacts_saved": n} if reachable else
                {"status": "none_found", "contacts_saved": n,
                 "reason": "no contacts with a usable email address (every one returned is invalid)"} if n else
                {"status": "none_found", "reason": "Hunter returned no contacts for this domain"})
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
