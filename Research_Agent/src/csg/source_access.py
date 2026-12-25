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
from .ats import adp, diagnostics, jazzhr, trinet
from .job_display import provider_name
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
    """The newest record of what detection saw: the newest re-detection (by its own time, then by the order it was
    stored), else the run's own ``_ats_detection``. An older re-check never stands in for a newer one."""
    kept = redetections(outcomes)
    if kept:
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        return max(enumerate(kept), key=lambda item: (_parse(item[1].get("at")) or oldest, item[0]))[1]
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
    """What happened when each page was asked to be opened in a browser: the last answer per address, except that a
    page the browser did open stays opened. A later ask for the same page that was refused only because the
    record's render limit was reached (``not_asked``) does not undo the drawing the record already holds."""
    states: dict[str, dict[str, Any]] = {}
    for r in renders:
        url = r.get("url")
        if not isinstance(url, str):
            continue
        if (states.get(url) or {}).get("state") == "rendered" and r.get("state") != "rendered":
            continue
        states[url] = r
    return states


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
    # "202 Accepted" with an empty body in place of a page is how a bot check that wants the browser to run a script
    # first answers (AWS WAF's Challenge action, for one): the page was withheld, not missing or down.
    challenged = [p for p in by(202) if not p.get("bytes")]
    if challenged:
        return _finding(ACCESS_DENIED, "careers_page", challenged[0]["url"], 202,
                        "The company's site answered HTTP 202 with an empty page instead of its careers page, the "
                        "answer a bot check gives when it wants a browser to run its script first, so the careers "
                        "pages could not be read.", (p["url"] for p in challenged))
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
        provider = provider_name(str(attempt["provider"])) if attempt.get("provider") else "Job"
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


# Vendors Research reads now, with the hosts their readable boards sit on. A hint for one of them comes from a record
# made before the reader existed (a newer record never keeps a hint for a board address it can read).
_READABLE_HOSTS: dict[str, Any] = {
    "ADP": lambda host: host == adp.HOST,
    "Gem": lambda host: host == "jobs.gem.com",
    "JazzHR": lambda host: host.endswith(".applytojob.com") and host.split(".")[0] not in jazzhr.NOT_A_BOARD,
    "TriNet Hire": lambda host: host == trinet.HOST,
    # Added in this release; an older record that kept one of these as a vendor hint
    # (before the adapter existed) is flagged so a re-detection reads the board.
    "Pinpoint": lambda host: host.endswith(".pinpointhq.com"),
    "Paylocity": lambda host: host == "recruiting.paylocity.com",
    "ApplicantPro": lambda host: host.endswith(".applicantpro.com"),
}


def readable_vendor(hint: Optional[dict[str, Any]]) -> bool:
    """A vendor hint for a kind of board Research reads now but that this company has not been re-detected for:
    ADP's Workforce Now recruitment address, or a Gem, JazzHR or TriNet Hire board. An older record kept only the
    host, so whether the page linked a board Research can read is learned by reading it again; a record that kept
    the address says so itself (a TriNet script with no company in it is still a vendor Research cannot read)."""
    if not hint:
        return False
    vendor, host = hint.get("vendor"), str(hint.get("host") or "").lower()
    on_host = _READABLE_HOSTS.get(vendor)
    if on_host is None or not on_host(host):
        return False
    return not hint.get("url") or diagnostics.readable_address(str(vendor), str(hint["url"]))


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
    for drawn in _dicts(record.get("renders")):
        for hint in _dicts(drawn.get("vendor_hints")):
            return {**hint, "page": drawn.get("url"), "rendered": True}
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


def source_status(outcomes: Any, ats_provider: Optional[str] = None,
                  hiring_signal: Optional[str] = None) -> dict[str, Any]:
    """Everything the company page says about why its job sources could not be read, from the stored record."""
    return {"access": access_status(outcomes), "vendor": vendor_hint(outcomes, ats_provider),
            "candidate": board_candidate(outcomes, ats_provider),
            "reasons": explain(outcomes, ats_provider, hiring_signal)}


# --------------------------------------------------------------------------
# reasons: one plain answer to "why is there no confirmed ATS?" and "why are there no confirmed jobs?"
# --------------------------------------------------------------------------
#
# The Dashboard used to show "unknown" for both whatever the cause. ``explain`` reads the same stored record as
# everything above (detection evidence, newest re-detection first, and job discovery's ledger) and names the
# cause, with the address and HTTP status it rests on when the record has them. It never says more than the
# record does: a board that was seen but not shown to be the company's is "ownership unconfirmed", never an ATS,
# and when the record cannot tell, the answer is "Reason not determined". Nothing here changes what is counted,
# scored or stored.

ATS_NOT_IDENTIFIED = "ats_not_identified"
UNSUPPORTED_ATS = "unsupported_ats"
ATS_NOT_RECHECKED = "ats_not_rechecked"
ATS_FOUND_ON_RECHECK = "ats_found_on_recheck"
ROLES_FOUND_ON_RECHECK = "roles_found_on_recheck"
BOARD_UNCONFIRMED = "board_ownership_unconfirmed"
NO_CAREERS_PAGE = "no_careers_page"
NO_OPEN_POSITIONS = "no_open_positions"
NO_OPEN_POSITIONS_UNCONFIRMED = "no_open_positions_unconfirmed"
# A board that shows it is the company's (its declared website, a link to the company) and lists no openings, found
# by its name or cited by research rather than linked from the company's own site: the company's board, not its ATS
# of record, and never a confirmed zero (nothing of the company's own says this board is where it hires).
BOARD_FOUND_NO_OPENINGS = "board_found_no_openings"
LISTINGS_UNVERIFIED = "listings_unverified"
TECHNICAL_ERROR = "technical_error"
NOT_DETERMINED = "not_determined"

# Codes that mean a source could not be read (as opposed to a source that was read and showed no ATS or no jobs).
INACCESSIBLE = frozenset({BLOCKED_403, RATE_LIMITED, ACCESS_DENIED, JS_REQUIRED, UNAVAILABLE})

_UNCONFIRMED_STATES = ("unproven_openings", "cited_unproven", "cited_empty", "ambiguous")
_LEDGER_KEY = "_job_discovery"


def _reason(code: str, label: str, detail: str, *, url: Any = None, http_status: Any = None,
            provider: Optional[str] = None) -> dict[str, Any]:
    return {"code": code, "label": label, "detail": detail,
            "url": url if isinstance(url, str) and url.startswith(("http://", "https://")) else None,
            "http_status": http_status if isinstance(http_status, int) and http_status > 0 else None,
            "inaccessible": code in INACCESSIBLE,
            **({"provider": provider} if provider else {})}


def _access_reason(access: dict[str, Any]) -> dict[str, Any]:
    status = access["status"]
    if status == BLOCKED_403:
        label = "Job board blocked (403)" if access.get("kind") == "job_board" else "Careers page blocked (403)"
    else:
        label = LABELS[status]
    return _reason(status, label, access.get("reason") or "", url=access.get("url"),
                   http_status=access.get("http_status"))


def _name(provider: Any) -> str:
    return provider_name(str(provider)) if provider else "job"


# How ``ats.ownership.proof`` showed a board is the company's, in words.
_PROOF_WORDS = {
    "declared_website": "the board names the company's website as its own",
    "openings_give_company_address": "its openings give the company's address",
    "board_links_company_website": "the board's own page links the company's site",
    "published_name": "the board publishes the company's name",
    "cited_address_names_company": "the tenant the vendor set up is named for the company",
}


def _candidate_reason(candidate: dict[str, Any]) -> Optional[dict[str, Any]]:
    provider, token, state = candidate.get("provider"), candidate.get("token"), candidate.get("state")
    name = _name(provider)
    board = f"{name} board" + (f" '{token}'" if token else "")
    if state in _UNCONFIRMED_STATES:
        detail = {
            "unproven_openings": f"A {board} lists {candidate.get('listed') or 'some'} openings, but nothing on the "
                                 "company's own site links it, so it is not shown to be this company's.",
            "cited_unproven": f"Research cited a {board}, but nothing on the company's own pages shows it is the "
                              "company's.",
            "cited_empty": f"Research cited a {board}; it lists no openings and nothing shows it is the company's.",
            "ambiguous": f"The careers page links several {name} boards, and none is shown to be this company's.",
        }[state]
        return _reason(BOARD_UNCONFIRMED, f"ATS board ownership unconfirmed ({name})", detail,
                       url=candidate.get("page"), provider=provider)
    if state == "owned_empty":
        how = _PROOF_WORDS.get(str(candidate.get("proof")), "the board shows it is the company's")
        source = "Research cited" if candidate.get("detected_by") in ("cited_source", "cited_lead") else "Research found"
        return _reason(BOARD_FOUND_NO_OPENINGS, f"{name} board found, no openings listed",
                       f"{source} a {board}; {how}, so it is the company's board. It lists no openings. Nothing on "
                       "the company's own site links it, so an empty board is not taken to mean the company is not "
                       "hiring.", url=candidate.get("page"), provider=provider)
    if state in ("unreachable", "rejected"):
        codes = [c for c in candidate.get("statuses") or [] if isinstance(c, int)]
        http = next((c for c in codes if c >= 400), None)
        detail = (f"The {board} the company's pages point to " +
                  (f"answered HTTP {http}" if http else "did not answer") + ", so it could not be checked.")
        return _reason(UNAVAILABLE, LABELS[UNAVAILABLE], detail, http_status=http, provider=provider)
    return None


def unmatched_board(record: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """A board a page of the company's own linked although its address does not resemble the company, and that
    nothing showed is the company's (``ats._linked_unmatched_board``). Seen, never the company's ATS."""
    if not isinstance(record, dict):
        return None
    return next(iter(_dicts(record.get("unmatched_boards"))), None)


def _unmatched_reason(found: dict[str, Any]) -> dict[str, Any]:
    name = _name(found.get("provider"))
    token = f" '{found['token']}'" if found.get("token") else ""
    return _reason(BOARD_UNCONFIRMED, f"ATS board ownership unconfirmed ({name})",
                   f"The careers page links a {name} board{token} whose name does not match the company's, and "
                   "nothing on the board shows it is the company's, so it is not taken as its ATS.",
                   url=found.get("page"), provider=found.get("provider"))


def _vendor_reason(hint: dict[str, Any]) -> dict[str, Any]:
    vendor = hint.get("vendor") or "an unrecognised vendor"
    url = hint.get("url") or hint.get("page")
    if hint.get("readable"):
        return _reason(ATS_NOT_RECHECKED, f"ATS found, not yet re-checked ({vendor})",
                       f"The careers page uses {vendor}, whose boards Research reads now; this company has not "
                       "been re-checked since, so no board is confirmed yet.", url=url)
    host = f" ({hint['host']})" if hint.get("host") else ""
    return _reason(UNSUPPORTED_ATS, f"Unsupported ATS provider ({vendor})" if hint.get("vendor") else
                   "Unsupported ATS provider",
                   f"The careers page uses {vendor}{host}, a job-board vendor Research cannot read.", url=url)


def _readable_page(record: Optional[dict[str, Any]]) -> Optional[str]:
    """The first of the company's own pages that answered with something readable (not a bot check, not a script
    shell the browser did not open)."""
    if not isinstance(record, dict):
        return None
    pages = [p for p in _dicts(record.get("pages")) if isinstance(p.get("url"), str)]
    drawn = _render_states(_dicts(record.get("renders")))
    shells = {u for u in _shells(pages) if (drawn.get(u) or {}).get("state") != "rendered"}
    readable = [p["url"] for p in pages if _status(p) == 200 and not p.get("block_page") and p["url"] not in shells]
    # The careers page itself when one was read, else the home page.
    return next((u for u in readable if not _is_root(u) and not _is_guess(u)), readable[0] if readable else None)


def _is_root(url: str) -> bool:
    """The company's home page (always read, whether or not it has a careers page)."""
    rest = url.split("://", 1)[-1]
    return "/" not in rest.rstrip("/") and not _is_guess(url)


def _no_careers_page(record: Optional[dict[str, Any]], ledger: dict[str, Any]) -> bool:
    if "no_careers_page" in (ledger.get("causes") or []):
        return True
    if ((ledger.get("stages") or {}).get("careers_page") or {}).get("status") == "no_careers_page":
        return True
    # From the pages alone (a re-check keeps no ledger of its own): every careers address tried answered 404, and
    # a guessed careers./jobs. host that did not answer says nothing. The home page answering does not count.
    pages = [p for p in _dicts((record or {}).get("pages")) if isinstance(p.get("url"), str) and not _is_root(p["url"])]
    return bool(pages) and all(_status(p) in (404, 410) or (_is_guess(p["url"]) and _status(p) == 0) for p in pages) \
        and any(_status(p) in (404, 410) for p in pages)


_RENDER_WHY = {
    "disabled": "this run had no browser to open it",
    "unavailable": "the browser could not start",
    "robots_disallow": "the site's robots.txt does not allow automated reads of it",
    "timeout": "the browser timed out opening it",
}


def _careers_shell(record: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """A careers page (not the home page) that answered with a script shell the browser did not open: its content,
    jobs and any job board included, is drawn by scripts, so what Research read of it is not the page."""
    if not isinstance(record, dict):
        return None
    pages = [p for p in _dicts(record.get("pages")) if isinstance(p.get("url"), str)]
    drawn = _render_states(_dicts(record.get("renders")))
    shells = {u for u in _shells(pages) if (drawn.get(u) or {}).get("state") != "rendered"}
    page = next((p for p in pages if p["url"] in shells and not _is_root(p["url"]) and not p.get("same_as")), None)
    if page is None:
        return None
    why = _RENDER_WHY.get((drawn.get(page["url"]) or {}).get("state"), "it was not opened in a browser")
    return _reason(JS_REQUIRED, LABELS[JS_REQUIRED],
                   f"The careers page draws its content with scripts, and {why}, so its jobs and any job board it "
                   "loads could not be read.", url=page["url"], http_status=200)


def _careers_read_empty(record: Optional[dict[str, Any]], ledger: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The careers page was read and lists no openings (not a confirmed zero: nothing the company controls says
    it has none, unless the page says so in words, and even then no board was read)."""
    stage = (ledger.get("stages") or {}).get("careers_page") or {}
    if stage.get("status") != "empty":
        return None
    page = next((p["url"] for p in _dicts((record or {}).get("pages")) if isinstance(p.get("url"), str)
                 and not _is_root(p["url"]) and not _is_guess(p["url"]) and _status(p) == 200
                 and not p.get("block_page") and not p.get("js_shell")), None)
    said = stage.get("states_none")
    return _reason(NO_OPEN_POSITIONS_UNCONFIRMED, "No open positions found (not confirmed)",
                   ("The careers page says no positions are open" if said else
                    "The careers page was read and lists no openings")
                   + "; no job board was read, so this is not a confirmed zero.", url=page,
                   http_status=200 if page else None)


def _ledger_for(outcomes: dict[str, Any], record: Optional[dict[str, Any]]) -> dict[str, Any]:
    """What job discovery concluded for the evidence shown. A re-check is newer than the run's ledger and keeps
    its own result; the run's ledger (its causes and stages) would describe sources that were read again since."""
    if isinstance(record, dict) and record.get("source") == "redetect" and isinstance(record.get("result"), dict):
        result = record["result"]
        return {"outcome": result.get("outcome"), "hiring_signal": result.get("hiring_signal"),
                "causes": result.get("causes") or [], "unverified": result.get("unverified") or 0,
                "stages": {"careers_page": result["careers_page"]} if isinstance(result.get("careers_page"), dict) else {}}
    ledger = outcomes.get(_LEDGER_KEY)
    return ledger if isinstance(ledger, dict) else {}


def _recheck(record: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The result a re-check (``csg redetect-ats``) kept, when the evidence shown is one. It is a reading of the
    company's sources that has not been applied: the company's ATS, hiring signal and counts are as the run left them."""
    if isinstance(record, dict) and record.get("source") == "redetect" and isinstance(record.get("result"), dict):
        return record["result"]
    return None


def _recheck_when(record: dict[str, Any]) -> str:
    moment = _parse(record.get("at"))
    return f" on {moment.strftime('%Y-%m-%d')}" if moment else ""


def _recheck_board_reason(record: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """A board the newest re-check found and read. Job discovery records a board only on the terms a run does (linked
    from the company's own page, or shown to be the company's), so this says no more than a run would have; it is
    still never called confirmed, because nothing has been applied."""
    result = _recheck(record)
    provider = result.get("ats_provider") if result else None
    if not provider:
        return None
    name = _name(provider)
    how = " through a link on its own careers page" if result.get("ats_detected_by") == "careers_page" else ""
    return _reason(ATS_FOUND_ON_RECHECK, f"ATS found on re-check ({name}), not yet applied",
                   f"A re-check{_recheck_when(record)} found and read the company's {name} board{how}. It has not "
                   "been applied to the company, so the stored ATS, hiring signal and counts are unchanged.",
                   url=result.get("careers_url"), provider=str(provider))


_NO_CAREERS = ("No careers page found", "No careers page was found on the company's site: the addresses Research "
               "tried answered 404 or led back to the home page.")


def _ats_reason(outcomes: Any, record: Optional[dict[str, Any]], ledger: dict[str, Any],
                access: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(record, dict):
        if _no_careers_page(None, ledger):
            return _reason(NO_CAREERS_PAGE, *_NO_CAREERS)
        return _reason(NOT_DETERMINED, "Reason not determined",
                       "This company was researched before detection kept a record of what it checked, so the "
                       "reason cannot be told from what is stored. A re-check (csg redetect-ats) records it.")
    found = _recheck_board_reason(record)
    if found:
        return found
    if access:
        return _access_reason(access)
    candidate = board_candidate(outcomes, None)
    if isinstance(candidate, dict):
        found = _candidate_reason(candidate)
        if found:
            return found
    hint = vendor_hint(outcomes, None)
    if hint:
        return _vendor_reason(hint)
    unmatched = unmatched_board(record)
    if unmatched:
        return _unmatched_reason(unmatched)
    shell = _careers_shell(record)
    if shell:
        return shell
    if _no_careers_page(record, ledger):
        return _reason(NO_CAREERS_PAGE, *_NO_CAREERS)
    page = _readable_page(record)
    if page:
        return _reason(ATS_NOT_IDENTIFIED, "ATS not identified",
                       "The careers page was read; it links no job board and names no job-board vendor Research "
                       "recognises.", url=page, http_status=200)
    return _reason(NOT_DETERMINED, "Reason not determined",
                   "The stored record shows no page that was read and no source that refused, so it cannot say why.")


def board_check(ledger: dict[str, Any]) -> Optional[dict[str, Any]]:
    """What reading the detected board showed, as separate facts (``jobs_discovery.board_verification``). A record
    from before those facts were kept gets them from its ATS stage's status, which says the same thing."""
    stage = (ledger.get("stages") or {}).get("ats") if isinstance(ledger, dict) else None
    if not isinstance(stage, dict):
        return None
    if isinstance(stage.get("verification"), dict):
        return stage["verification"]
    state = {"done": "open_positions_found", "empty": "no_open_positions", "unproven": "ownership_unconfirmed",
             "unreachable": "board_inaccessible", "failed": "extraction_failed",
             "not_detected": "not_detected"}.get(str(stage.get("status")))
    if state is None:
        return None
    listed = stage.get("found") if state == "open_positions_found" else stage.get("listed")
    return {"state": state, "ats_detected": state != "not_detected",
            "board_accessed": None if state == "not_detected" else state not in ("board_inaccessible",
                                                                                 "extraction_failed"),
            "openings": listed if isinstance(listed, int) else 0 if state == "no_open_positions" else None}


def _board_read(ledger: dict[str, Any], ats_provider: Optional[str]) -> str:
    """One sentence on what the company's board showed, when it was read; else nothing."""
    check = board_check(ledger)
    stage = (ledger.get("stages") or {}).get("ats") or {}
    name = _name(stage.get("provider") or ats_provider)
    if not check or not check.get("board_accessed"):
        return ""
    if check["state"] == "no_open_positions":
        standing = check.get("standing_entries")
        if isinstance(standing, int) and standing:
            return (f"The company's {name} board was read and lists no vacancy, only {standing} general-application "
                    f"or talent-pool entr{'y' if standing == 1 else 'ies'}.")
        return f"The company's {name} board was read and lists no openings."
    if check["state"] == "open_positions_found" and isinstance(check.get("openings"), int):
        count = check["openings"]
        return f"The company's {name} board was read and lists {count} opening{'s' if count != 1 else ''}."
    return ""


def _jobs_reason(outcomes: Any, ats_provider: Optional[str], hiring_signal: Optional[str],
                 record: Optional[dict[str, Any]], ledger: dict[str, Any],
                 access: Optional[dict[str, Any]]) -> dict[str, Any]:
    outcome = ledger.get("outcome")
    causes = ledger.get("causes") or []
    result = _recheck(record)
    # The newest re-check is the newest reading of the company's sources: its own hiring signal says what it saw.
    signal = (result.get("hiring_signal") if result else None) or hiring_signal or ledger.get("hiring_signal")
    if result and signal == "confirmed":
        name = _name(result.get("ats_provider")) if result.get("ats_provider") else None
        count = result.get("verified") if isinstance(result.get("verified"), int) else 0
        roles = f"{count} current role{'s' if count != 1 else ''}" if count else "current roles"
        return _reason(ROLES_FOUND_ON_RECHECK, "Open roles found on re-check, not yet applied",
                       f"A re-check{_recheck_when(record)} verified {roles}"
                       + (f" on the company's {name} board" if name else "") + ". It has not been applied to the "
                       "company, so none is counted yet.", url=result.get("careers_url"),
                       provider=str(result["ats_provider"]) if result.get("ats_provider") else None)
    if signal == "none":
        ats_provider = ats_provider or ((result or {}).get("ats_provider"))
        where = (f"The company's {_name(ats_provider)} board was read and lists no open roles." if ats_provider else
                 "A source the company controls (its careers page or the board its site links) was read and lists "
                 "no open roles.")
        if result and result.get("hiring_signal") == "none":
            return _reason(NO_OPEN_POSITIONS, "No open positions found on re-check",
                           f"On a re-check{_recheck_when(record)}: {where[0].lower()}{where[1:]} It has not been "
                           "applied to the company.", url=result.get("careers_url"))
        return _reason(NO_OPEN_POSITIONS, "No open positions found", where)
    if outcome == "failed_technical_error":
        return _reason(TECHNICAL_ERROR, "Job discovery failed (technical error)",
                       "A source could not be read because of an error on our side, not the company's. A later run "
                       "may read it.")
    if access and (not ledger or outcome == "incomplete_sources_inaccessible"
                   or {"source_unreadable", "careers_pages_unreachable"} & set(causes)):
        return _access_reason(access)
    if {"source_unreadable", "careers_pages_unreachable"} & set(causes):
        return _reason(UNAVAILABLE, LABELS[UNAVAILABLE],
                       "A job source the company's pages point to could not be read.")
    candidate = None if ats_provider else board_candidate(outcomes, None)
    if "board_unproven" in causes or (not ledger and isinstance(candidate, dict)):
        found = _candidate_reason(candidate) if isinstance(candidate, dict) else None
        if found and found["code"] == BOARD_UNCONFIRMED:
            return found
        stage = (ledger.get("stages") or {}).get("ats") or {}
        if "board_unproven" in causes:
            name = _name(stage.get("provider"))
            return _reason(BOARD_UNCONFIRMED, f"ATS board ownership unconfirmed ({name})",
                           f"A {name} board lists openings, but nothing shows it is this company's, so none is "
                           "counted.", provider=stage.get("provider"))
    if "roles_unconfirmed" in causes:
        claims, unverified = ledger.get("research_claims") or 0, ledger.get("unverified") or 0
        seen = [f"{claims} reported by research" if claims else "", f"{unverified} found unverified" if unverified else ""]
        counts = " and ".join(x for x in seen if x)
        # Unconfirmed links came from the company's own page: point at it. Research claims have no page of ours.
        page = _readable_page(record) if unverified and not ats_provider else None
        board = _board_read(ledger, ats_provider)
        return _reason(LISTINGS_UNVERIFIED, "Job listings could not be verified",
                       "Roles were reported" + (f" ({counts})" if counts else "") + ", but no source the company "
                       "controls shows them as current openings, so none is counted." + (f" {board}" if board else ""),
                       url=page, http_status=200 if page else None)
    if _no_careers_page(record, ledger) and not ats_provider:
        return _reason(NO_CAREERS_PAGE, *_NO_CAREERS)
    hint = None if ats_provider else vendor_hint(outcomes, None)
    if hint:
        return _vendor_reason(hint)
    shell = None if ats_provider else _careers_shell(record)
    if shell:
        return shell
    empty = None if ats_provider else _careers_read_empty(record, ledger)
    if empty:
        return empty
    if outcome == "no_open_jobs_found":
        return _reason(NO_OPEN_POSITIONS_UNCONFIRMED, "No open positions found (not confirmed)",
                       "Every source answered and none lists an opening, but no source the company controls says "
                       "it has none, so this is not a confirmed zero.")
    if "ats_not_detected" in causes or "web_search_not_run" in causes:
        detail = ("No job board was identified and the company's pages show no listing Research could read"
                  + (", and the web search for openings did not run" if "web_search_not_run" in causes else "")
                  + ", so whether it is hiring could not be verified.")
        return _reason(LISTINGS_UNVERIFIED, "Job listings could not be verified", detail,
                       url=_readable_page(record))
    if "technical_error" in causes:
        return _reason(TECHNICAL_ERROR, "Job discovery failed (technical error)",
                       "A source could not be read because of an error on our side, not the company's.")
    if not ledger:
        return _reason(NOT_DETERMINED, "Reason not determined",
                       "This company was researched before job discovery kept a record of what it read, so the "
                       "reason cannot be told from what is stored.")
    return _reason(NOT_DETERMINED, "Reason not determined",
                   "The stored record does not say why no opening was confirmed.")


def explain(outcomes: Any, ats_provider: Optional[str] = None,
            hiring_signal: Optional[str] = None) -> dict[str, Optional[dict[str, Any]]]:
    """Why a company has no confirmed ATS (``ats``) and why it has no confirmed open role (``jobs``), each
    ``None`` when there is nothing to explain (an ATS is recorded; the hiring signal is confirmed).

    Each reason is ``{code, label, detail, url, http_status, inaccessible[, provider]}``: ``label`` is what the
    Dashboard shows, ``inaccessible`` tells a source that could not be read from one that was read and showed
    nothing, and ``url`` / ``http_status`` are the stored ones the reason rests on (None when the record has none).
    """
    outcomes = outcomes if isinstance(outcomes, dict) else {}
    record = latest_evidence(outcomes)
    ledger = _ledger_for(outcomes, record)
    access = access_status(outcomes)
    return {
        "ats": None if ats_provider else _ats_reason(outcomes, record, ledger, access),
        "jobs": None if hiring_signal == "confirmed" else _jobs_reason(outcomes, ats_provider, hiring_signal,
                                                                         record, ledger, access),
    }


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
    "found_on_recheck": ("a re-check found and read the company's board; the result has not been applied", "review"),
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
    elif _recheck_board_reason(record) and not row.get("ats_provider"):
        result = _recheck(record) or {}
        categories.append("found_on_recheck")
        detail.update({"board": f"{result.get('ats_provider')}:{result.get('ats_token')}",
                       **({"url": result["careers_url"]} if result.get("careers_url") else {})})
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
        unmatched = None if row.get("ats_provider") else unmatched_board(record)
        if unmatched and "unproven_board" not in categories:
            categories.append("unproven_board")
            detail.setdefault("board", f"{unmatched.get('provider')}:{unmatched.get('token')}")
            detail.setdefault("url", unmatched.get("page"))
        if row.get("ats_provider") and not categories:
            claims = (ledger or {}).get("research_claims") or 0
            categories.append("board_read_roles_unconfirmed" if claims else "board_read_no_roles")
        if not categories:
            causes = (ledger or {}).get("causes") or []
            categories.append("no_careers_page" if "no_careers_page" in causes else "no_ats_found")
    primary = categories[0]
    return {"category": primary, "also": categories[1:], "summary": CATEGORIES[primary][0],
            "fix": CATEGORIES[primary][1], **detail}
