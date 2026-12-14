"""Why a company's job sources could not be read, said as what happened.

A company with no ATS and no confirmed job signal used to read "ATS unknown" whatever the cause. The
evidence to tell the causes apart is already stored in ``research_outcomes["_ats_detection"]`` (every
careers page read with its HTTP status, every board checked with the statuses it answered); this module
reads it, and only reads it. It is computed when a company is shown, from the stored record, so records
written before this module existed are explained too and nothing stored is rewritten.

What it says, in order of how much it blocks a reader:

* ``blocked_403``       the company's site refused every request (usually bot protection)
* ``rate_limited_429``  the site, or a job board its pages link, throttled us
* ``access_denied``     401/451, or a bot-check page served in place of the page
* ``javascript_required`` the page that answered is a script shell: its jobs, if any, are drawn in the
                        browser, and Research does not run page scripts
* ``source_unavailable`` the site or board did not answer (an outage or a network failure)

None of these is "no careers page" (every guessed address answered 404: the company has none that was
found) and none is "no open roles" (a page was read and lists none). Those stay what job discovery says.
A blocked source is a source to review by hand or to try again later, never a finding about the company.
Nothing here decides what counts as a job, whose board a board is, or what is scored.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from . import db
from .ats import adp
from .ats.diagnostics import KEY, UNSUPPORTED_VENDORS

BLOCKED_403 = "blocked_403"
RATE_LIMITED = "rate_limited_429"
ACCESS_DENIED = "access_denied"
JS_REQUIRED = "javascript_required"
UNAVAILABLE = "source_unavailable"

LABELS = {
    BLOCKED_403: "Blocked (403)",
    RATE_LIMITED: "Rate limited (429)",
    ACCESS_DENIED: "Access denied",
    JS_REQUIRED: "JavaScript required",
    UNAVAILABLE: "Source unavailable",
}

# How long a source that refused or throttled us is left alone, by the status that stopped it (``csg.redetect``).
COOLDOWN_HOURS = {403: 72, 401: 72, 451: 72, 429: 1}
DEFAULT_COOLDOWN_HOURS = 24


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def redetections(outcomes: Any) -> list[dict[str, Any]]:
    """The re-detections appended to a stored company (``csg redetect-ats``), oldest first. They are kept as
    ``{"entries": [...]}``: every value in ``research_outcomes`` is an object."""
    held = outcomes.get(db.REDETECTIONS_KEY) if isinstance(outcomes, dict) else None
    kept = held.get("entries") if isinstance(held, dict) else None
    return [item for item in kept if isinstance(item, dict)] if isinstance(kept, list) else []


def latest_evidence(outcomes: Any) -> Optional[dict[str, Any]]:
    """The newest record of what detection saw: the last re-detection, else the run's own ``_ats_detection``."""
    kept = redetections(outcomes)
    if kept:
        return kept[-1]
    record = outcomes.get(KEY) if isinstance(outcomes, dict) else None
    return record if isinstance(record, dict) else None


def _retry_after(record: dict[str, Any], status: int) -> Optional[str]:
    """When a host that refused us may be asked again, from the time it was refused, when the record has one."""
    entries = [e for e in (record.get("blocked_hosts") or {}).values() if isinstance(e, dict) and _parse(e.get("at"))]
    if not entries:
        return None
    at = max(_parse(e["at"]) for e in entries)
    return (at + timedelta(hours=COOLDOWN_HOURS.get(status, DEFAULT_COOLDOWN_HOURS))).strftime("%Y-%m-%dT%H:%M:%SZ")


# A page this small that repeats at several addresses, from before pages recorded their own readable text.
LEGACY_SHELL_BYTES = 8000
MAX_URLS = 5
_BOARD_STEPS = ("careers_page", "cited_lead", "stored_board")
_BOARD_READS = ("fetch", "cited_lead_fetch", "stored_board_fetch")


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _is_guess(url: str) -> bool:
    """careers.<domain> and jobs.<domain> are tried on every company; one that does not answer says nothing."""
    host = url.split("://", 1)[-1].split("/", 1)[0].lower()
    return host.startswith(("careers.", "jobs."))


def _status(entry: dict[str, Any]) -> int:
    try:
        return int(entry.get("status"))
    except (TypeError, ValueError):
        return -1


def _shells(pages: list[dict[str, Any]]) -> set[str]:
    """Addresses whose page is a script shell: flagged by the page's own readable text when it was recorded,
    else (an older record) a small page that was served again at other addresses."""
    repeated = {p.get("same_as") for p in pages if p.get("same_as")}
    found: set[str] = set()
    for page in pages:
        if _status(page) != 200 or page.get("block_page"):
            continue
        if page.get("js_shell"):
            found.add(page["url"])
        elif ("text_chars" not in page and (page.get("bytes") or 0) < LEGACY_SHELL_BYTES
              and (page.get("same_as") or page.get("url") in repeated)):
            found.add(page["url"])
    return found


def _finding(status: str, kind: str, url: str, http_status: Optional[int], reason: str,
             urls: Optional[Iterable[str]] = None) -> dict[str, Any]:
    return {"status": status, "label": LABELS[status], "kind": kind, "url": url, "http_status": http_status,
            "urls": list(dict.fromkeys(urls or [url]))[:MAX_URLS], "reason": reason}


def _render_states(renders: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """What happened when each page was asked to be opened in a browser (the last answer per address)."""
    return {r["url"]: r for r in renders if isinstance(r.get("url"), str)}


def _site_finding(pages: list[dict[str, Any]], renders: Optional[list[dict[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """What stopped the company's own careers pages from being read, when none could be."""
    shells = _shells(pages)
    drawn = _render_states(renders or [])
    # A script shell the browser opened was read: what it showed is in the record, so it is not "needs a browser".
    shells = {u for u in shells if (drawn.get(u) or {}).get("state") != "rendered"}
    readable = [p for p in pages if _status(p) == 200 and not p.get("block_page") and p["url"] not in shells]
    if readable:
        return None
    own = [p for p in pages if not (_is_guess(p["url"]) and _status(p) in (0, 404))]

    def by(*codes: int) -> list[dict[str, Any]]:
        return [p for p in own if _status(p) in codes]

    walls = [p for p in own if _status(p) == 200 and p.get("block_page")]
    def protected(found: list[dict[str, Any]]) -> str:
        service = next((p.get("protection") for p in found if p.get("protection")), None)
        return f" The refusal page comes from {service}." if service else ""

    refused = by(403)
    if refused:
        return _finding(BLOCKED_403, "careers_page", refused[0]["url"], 403,
                        "The company's site refused our requests with HTTP 403 (usually bot protection), so its "
                        "careers pages could not be read." + protected(refused), (p["url"] for p in refused))
    throttled = by(429)
    if throttled:
        return _finding(RATE_LIMITED, "careers_page", throttled[0]["url"], 429,
                        "The company's site throttled our requests (HTTP 429), so its careers pages were not read."
                        + protected(throttled), (p["url"] for p in throttled))
    denied = by(401, 451) or walls
    if denied:
        code = _status(denied[0])
        return _finding(ACCESS_DENIED, "careers_page", denied[0]["url"], code if code != 200 else None,
                        ("The company's site answered HTTP %d (access not allowed)." % code) if code != 200 else
                        "The company's site served a bot-check or access-denied page instead of its careers page.",
                        (p["url"] for p in denied))
    down = [p for p in own if _status(p) >= 500]
    if down:
        return _finding(UNAVAILABLE, "careers_page", down[0]["url"], _status(down[0]),
                        "The company's site answered with a server error, so its careers pages could not be read.",
                        (p["url"] for p in down))
    if shells:
        first = next(p for p in pages if p["url"] in shells)
        tried = [drawn[u] for u in shells if u in drawn]
        if any(t.get("state") == "robots_disallow" for t in tried):
            how = ("Its robots.txt does not allow automated reads of the page, so Research did not open it in a "
                   "browser either.")
        elif any(t.get("state") in ("refused", "timeout", "error", "unavailable", "offsite_redirect") for t in tried):
            why = next(t for t in tried if t.get("state") in ("refused", "timeout", "error", "unavailable", "offsite_redirect"))
            how = (f"Research tried to open it in a browser and could not ({why['state'].replace('_', ' ')}"
                   + (f": {why['detail']}" if why.get("detail") else "") + ").")
        else:
            how = ("No browser opened it for this record (browser rendering was off or not installed on the worker "
                   "that read it), so any jobs it draws were not seen.")
        return _finding(JS_REQUIRED, "careers_page", first["url"], 200,
                        "The page that answered is almost all script and shows no text without running it, so it looks "
                        "like a script-rendered site whose jobs, if any, are drawn in the browser. " + how,
                        (p["url"] for p in pages if p["url"] in shells))
    if own and all(_status(p) == 0 for p in own):
        return _finding(UNAVAILABLE, "careers_page", own[0]["url"], 0,
                        "The company's site did not answer (a network failure or a timeout).",
                        (p["url"] for p in own))
    return None


def _board_findings(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Job boards the company's pages or research point at that refused or throttled us."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for attempt in attempts:
        step = attempt.get("step")
        if step not in _BOARD_STEPS + _BOARD_READS or attempt.get("result") != "unreachable":
            continue
        key = (attempt.get("provider"), attempt.get("token"))
        if key in seen:
            continue
        codes = [c for c in attempt.get("statuses") or [] if isinstance(c, int)]
        provider = str(attempt.get("provider") or "job").capitalize()
        url = attempt.get("address") or f"{provider} board '{attempt.get('token')}'"
        if 429 in codes:
            status, http = RATE_LIMITED, 429
            reason = f"The {provider} board the company's pages point to throttled our request (HTTP 429)."
        elif 403 in codes:
            status, http = BLOCKED_403, 403
            reason = f"The {provider} board the company's pages point to refused our request (HTTP 403)."
        elif 401 in codes:
            status, http = ACCESS_DENIED, 401
            reason = f"The {provider} board the company's pages point to answered HTTP 401."
        else:
            status, http = UNAVAILABLE, next((c for c in codes if c >= 500), 0)
            reason = f"The {provider} board the company's pages point to did not answer."
        seen.add(key)
        found.append(_finding(status, "job_board", url, http, reason))
    return found


def access_status(outcomes: Any) -> Optional[dict[str, Any]]:
    """The explicit status for a company whose sources could not be read, from its stored research outcomes,
    or None when they could (including when they were read and held no jobs)."""
    record = latest_evidence(outcomes)
    if not isinstance(record, dict):
        return None
    pages = [p for p in _dicts(record.get("pages")) if isinstance(p.get("url"), str)]
    findings = [f for f in [_site_finding(pages, _dicts(record.get("renders"))),
                            *_board_findings(_dicts(record.get("attempts")))] if f]
    if not findings:
        return None
    top = findings[0]
    temporary = top["status"] in (RATE_LIMITED, UNAVAILABLE)
    retry = _retry_after(record, top.get("http_status") or 403) if top["status"] != JS_REQUIRED else None
    protection = next((p.get("protection") for p in pages if p.get("protection") and p["url"] in top["urls"]), None)
    return {
        **top,
        "sources": findings,
        "requests_skipped": sum(1 for p in pages if p.get("skipped")),
        "manual_review": True,
        **({"protection": protection} if protection else {}),
        **({"retry_after": retry} if retry else {}),
        "next_step": (
            ("Temporary: a later re-check (csg redetect-ats) may read it." if temporary else
             "Not retried while the site refuses" + (f" (not before {retry})" if retry else "")
             + ": open the page in a browser to see whether it lists jobs, or ask the company for access.")
            if top["status"] != JS_REQUIRED else
            "Open the page by hand, or re-detect on a worker with browser rendering (RESEARCH_JS_RENDER, Playwright)."
            if not any(r.get("state") == "rendered" for r in _dicts(record.get("renders"))) else
            "Open the page by hand."),
    }


def readable_vendor(hint: Optional[dict[str, Any]]) -> bool:
    """A vendor hint for a kind of board Research reads now but that this company has not been re-detected for:
    ADP's Workforce Now recruitment address (an older record kept only the host, so whether it carried a board id
    is learned by reading it again)."""
    return bool(hint and hint.get("vendor") == "ADP" and hint.get("host") == adp.HOST
                and (not hint.get("url") or adp.LINK_RE.search(str(hint["url"]))))


def vendor_hint(outcomes: Any, ats_provider: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The unsupported (or newly readable) vendor hint, with ``readable`` set when Research reads it now."""
    hint = _vendor_hint(outcomes, ats_provider)
    return {**hint, "readable": True} if readable_vendor(hint) else hint


def _vendor_hint(outcomes: Any, ats_provider: Optional[str] = None) -> Optional[dict[str, Any]]:
    """An unsupported job-board vendor the company's pages carry, for a company with no ATS recorded. Read from
    the stored hint, else from the hosts of the scripts and frames its careers pages load (stored on older records)."""
    if ats_provider:
        return None
    record = latest_evidence(outcomes)
    if not isinstance(record, dict):
        return None
    if isinstance(record.get("ats_vendor_hint"), dict):
        return record["ats_vendor_hint"]
    pages = _dicts(record.get("pages"))
    for page in pages:
        for hint in _dicts(page.get("vendor_hints")):
            return {**hint, "page": page.get("url")}
    for page in pages:
        for host in page.get("script_hosts") or []:
            for name, pattern in UNSUPPORTED_VENDORS:
                if isinstance(host, str) and pattern.search(host):
                    return {"vendor": name, "host": host, "page": page.get("url")}
    return None


def board_candidate(outcomes: Any, ats_provider: Optional[str] = None) -> Optional[dict[str, Any]]:
    """A board seen but not confirmed as the company's, for a company with no ATS recorded: the stored candidate,
    else (a record from before cited boards were remembered) a board research cited that listed openings."""
    if ats_provider:
        return None
    record = latest_evidence(outcomes)
    if not isinstance(record, dict):
        return None
    if isinstance(record.get("ats_candidate"), dict):
        return record["ats_candidate"]
    ambiguous = _dicts(record.get("ambiguous_boards"))
    if ambiguous:
        # One page linked several boards of a vendor whose address names no company: none is shown to be the company's.
        first = ambiguous[0]
        return {"provider": first.get("provider"), "token": ", ".join(first.get("boards") or [])[:120],
                "detected_by": "careers_page", "state": "ambiguous", "boards": first.get("boards"),
                "page": first.get("page")}
    for attempt in _dicts(record.get("attempts")):
        if attempt.get("step") == "cited_lead_fetch" and attempt.get("result") == "read" and attempt.get("count"):
            return {"provider": attempt.get("provider"), "token": attempt.get("token"),
                    "detected_by": "cited_lead", "state": "cited_unproven", "listed": attempt.get("count")}
    return None


def source_status(outcomes: Any, ats_provider: Optional[str] = None) -> dict[str, Any]:
    """Everything the company page says about why its job sources could not be read, from the stored record."""
    return {"access": access_status(outcomes), "vendor": vendor_hint(outcomes, ats_provider),
            "candidate": board_candidate(outcomes, ats_provider)}


# --------------------------------------------------------------------------
# the audit: every company with no confirmed job signal, in a category with its way forward
# --------------------------------------------------------------------------

# category -> (what it is, what it takes). "redetect": the pipeline can fix it by itself, by reading the sources
# again (``csg redetect-ats``); "later": it will clear on its own and a re-check reads it; "access": needs
# access Research does not have; "adapter": needs a reader built and checked against a real answer from that
# vendor; "review": a person decides; "none": working as designed.
CATEGORIES: dict[str, tuple[str, str]] = {
    "no_evidence_recorded": ("run before detection kept any evidence; nothing can be said from the record", "redetect"),
    "adapter_available": ("the careers page links a job board Research can now read: it has not been re-detected", "redetect"),
    BLOCKED_403: ("the site refuses requests (bot protection)", "access"),
    ACCESS_DENIED: ("the site denies access or serves a bot check", "access"),
    RATE_LIMITED: ("a source throttled us", "later"),
    UNAVAILABLE: ("a source did not answer", "later"),
    JS_REQUIRED: ("a script-rendered page: its jobs are drawn in the browser (needs a worker with a browser)", "redetect"),
    "unsupported_vendor": ("the careers page links a job-board vendor Research cannot read", "adapter"),
    "unproven_board": ("a board with openings exists but nothing shows it is the company's", "review"),
    "board_read_roles_unconfirmed": ("the board was read; research reported roles it does not list", "none"),
    "board_read_no_roles": ("the board was read and lists no verifiable role", "none"),
    "no_careers_page": ("no careers page was found: every address answered 404 or with the home page", "none"),
    "no_ats_found": ("careers page read, no board or vendor identified; jobs, if any, are not in the page", "review"),
}


def audit(row: dict[str, Any]) -> dict[str, Any]:
    """The category of one stored company with no confirmed job signal: the cause, whether it can be fixed
    automatically, and the address to look at. ``row`` has ``research_outcomes`` and ``ats_provider``."""
    outcomes = row.get("research_outcomes") or {}
    record = latest_evidence(outcomes)
    ledger = outcomes.get("_job_discovery") if isinstance(outcomes, dict) else None
    categories: list[str] = []
    detail: dict[str, Any] = {}
    access = access_status(outcomes)
    if not isinstance(record, dict):
        categories.append("no_evidence_recorded")
    else:
        if access:
            categories.append(access["status"])
            detail["url"] = access["url"]
        vendor = vendor_hint(outcomes, row.get("ats_provider"))
        if vendor:
            # ADP's Workforce Now recruitment address is read now (``ats.adp``). A record that kept only the host cannot
            # say whether the link carried a board id: it is read again to find out.
            categories.append("adapter_available" if vendor.get("readable") else "unsupported_vendor")
            detail["vendor"] = vendor.get("vendor")
            detail.setdefault("url", vendor.get("url") or vendor.get("page"))
        candidate = board_candidate(outcomes, row.get("ats_provider"))
        if isinstance(candidate, dict) and candidate.get("state") in ("unproven_openings", "cited_unproven", "ambiguous"):
            categories.append("unproven_board")
            detail["board"] = f"{candidate.get('provider')}:{candidate.get('token')}"
        if row.get("ats_provider") and not categories:
            claims = (ledger or {}).get("research_claims") or 0
            categories.append("board_read_roles_unconfirmed" if claims else "board_read_no_roles")
        if not categories:
            causes = (ledger or {}).get("causes") or []
            categories.append("no_careers_page" if "no_careers_page" in causes else "no_ats_found")
    primary = categories[0]
    return {"category": primary, "also": categories[1:], "summary": CATEGORIES[primary][0],
            "fix": CATEGORIES[primary][1], **detail}
