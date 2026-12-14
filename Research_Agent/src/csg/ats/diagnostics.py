"""What ATS detection tried and what it saw. Evidence only: nothing here decides
whose board a board is, what counts as an opening, or what is recorded as a
company's ATS.

Before this, detection answered "is this a board?" with a bare True or False, and
swallowed errors, so a board that was linked but could not be read (a refusal, a
throttle, an outage) looked exactly like one that is not a board at all. Both
ended as "ATS: Unknown" with nothing stored to tell them apart.

Three things live here:

* a run-scoped log (``recording``) that detection appends to: one entry per board
  check (``attempts``) and one per careers page read (``pages``);
* ``checked_verify``: the adapters' own ``verify`` run through a wrapper that
  notes the HTTP statuses it saw, so the answer is one of ``board``,
  ``not_a_board`` or ``unreachable``. For a board the company's pages link, that
  research cited, or that an earlier run stored, an answer that failed on a throttle
  or an outage (429, 5xx) is asked once more, once per board per run however many
  places meet it; a refusal (403) or a network failure (0)
  is not, because the fetcher keeps those for an hour and a second ask would only
  read the same answer back. A board guessed from the company's name is never asked
  twice: a guess that fails says nothing, and an outage would double every guess;
* ``checked_fetch``: the same for reading a board's openings. An empty read that came
  with a refusal or an outage is recorded as ``unreachable``, not as a board with no
  openings. It only records; what job discovery concludes is unchanged;
* ``summarize``: the record stored under ``research_outcomes["_ats_detection"]``,
  including ``ats_candidate``, a board seen but not confirmed. A candidate is a
  label for a person to read ("Rippling, unconfirmed"). It is never counted,
  never scored and never written to ``ats_provider``;
* ``vendor_hints``: a job-board vendor Research cannot read (iCIMS, Jobvite, ...) whose address
  a careers page literally carries. Said as a fact about the page ("links an iCIMS job board"),
  so an ATS nobody supports is told apart from no ATS at all. Never a provider, never a count.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

KEY = "_ats_detection"
VERSION = 1

MAX_ATTEMPTS = 60
MAX_PAGES = 12
MAX_HOSTS = 12

# What verify said.
BOARD = "board"
NOT_A_BOARD = "not_a_board"
UNREACHABLE = "unreachable"
ERROR = "error"

# A throttle or an outage is asked again once. The fetcher caches 0 and 403 for an
# hour (http._TRANSIENT_STATUSES), so asking again for those would not reach the host.
RETRY_DELAY_SECONDS = 2.0
# The steps whose board address comes from the company's pages, from research, or from
# an earlier run. Only these are asked again.
RETRY_STEPS = ("careers_page", "cited_lead", "stored_board")
READ = "read"
EMPTY = "empty"


def _refused_or_down(status: int) -> bool:
    return status in (0, 403, 429) or status >= 500


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


@dataclass
class Log:
    attempts: list[dict[str, Any]] = field(default_factory=list)
    pages: list[dict[str, Any]] = field(default_factory=list)
    dropped: int = 0
    # Guessed boards that do not exist, by provider: counted, not listed one by one.
    not_a_board: dict[str, int] = field(default_factory=dict)
    # Boards already asked a second time in this run: one board is paused for once, however many
    # places (the careers page, a cited address, a job page's link) meet it.
    retried: set[tuple[str, str]] = field(default_factory=set)


_LOG: ContextVar[Optional[Log]] = ContextVar("csg_ats_detection_log", default=None)


@contextmanager
def recording(log: Optional[Log] = None) -> Iterator[Log]:
    """Collect what detection does inside the block. Given a log, the block adds to it, so one
    record can cover detection and the job discovery that follows it."""
    log = log if log is not None else Log()
    token = _LOG.set(log)
    try:
        yield log
    finally:
        _LOG.reset(token)


def read_pages(stored_outcomes: Any = None) -> list[str]:
    """Addresses of careers pages detection read and got a page back from, this run's log first and
    then the record an earlier run stored. Repeats of a page already read are left out. Only an
    address: whether it is the company's own is for the reader to check before it reads it."""
    pages: list[Any] = []
    log = _LOG.get()
    if log is not None:
        pages.extend(log.pages)
    record = stored_outcomes.get(KEY) if isinstance(stored_outcomes, dict) else None
    if isinstance(record, dict) and isinstance(record.get("pages"), list):
        pages.extend(record["pages"])
    found: list[str] = []
    for page in pages:
        url = page.get("url") if isinstance(page, dict) else None
        if isinstance(url, str) and page.get("status") == 200 and not page.get("same_as") and url not in found:
            found.append(url)
    return found


def note_attempt(**entry: Any) -> None:
    log = _LOG.get()
    if log is None:
        return
    if len(log.attempts) >= MAX_ATTEMPTS:
        log.dropped += 1
        return
    log.attempts.append({key: value for key, value in entry.items() if value is not None})


def note_page(**entry: Any) -> None:
    log = _LOG.get()
    if log is None:
        return
    if len(log.pages) >= MAX_PAGES:
        log.dropped += 1
        return
    log.pages.append({key: value for key, value in entry.items() if value is not None})


# --------------------------------------------------------------------------
# board checks
# --------------------------------------------------------------------------

class _StatusRecorder:
    """The fetcher an adapter's ``verify`` is given: the same answers, plus the statuses seen."""

    def __init__(self, fetcher: Any) -> None:
        self._fetcher = fetcher
        self.statuses: list[int] = []

    def _remember(self, result: Any) -> None:
        """Note a response's status. Evidence never changes what the adapter is given: an answer
        with no readable status is passed on untouched and simply not counted."""
        try:
            self.statuses.append(int(result[0]))
        except Exception:
            pass

    async def get(self, url: str) -> tuple[int, Any]:
        result = await self._fetcher.get(url)
        self._remember(result)
        return result

    async def get_json(self, url: str) -> tuple[int, Any]:
        result = await self._fetcher.get_json(url)
        self._remember(result)
        return result

    async def post_json(self, url: str, json_body: dict[str, Any]) -> tuple[int, Any]:
        result = await self._fetcher.post_json(url, json_body)
        self._remember(result)
        return result

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._fetcher, name)        # AttributeError for what the fetcher lacks
        if name != "get_page":
            return attribute

        async def get_page(url: str) -> tuple[int, str, str]:
            result = await attribute(url)
            self._remember(result)
            return result
        return get_page


def classify(ok: bool, statuses: list[int]) -> str:
    if ok:
        return BOARD
    return UNREACHABLE if any(_refused_or_down(s) for s in statuses) else NOT_A_BOARD


async def checked_verify(
    fetcher: Any, adapter: Any, provider: str, token: str, *, step: str, address: Optional[str] = None,
) -> bool:
    """``adapter.verify`` with its outcome recorded. Returns exactly what verify returns;
    an exception from verify is recorded and raised again, as it was before."""
    retried = False
    while True:
        recorder = _StatusRecorder(fetcher)
        try:
            ok = bool(await adapter.verify(recorder, token))
        except Exception as exc:
            note_attempt(step=step, provider=provider, token=token, address=address, result=ERROR,
                         error=type(exc).__name__, statuses=_distinct(recorder.statuses) or None,
                         retried=retried or None)
            try:
                exc._csg_logged = True      # type: ignore[attr-defined]
            except Exception:
                pass
            raise
        result = classify(ok, recorder.statuses)
        log = _LOG.get()
        if (result == UNREACHABLE and not retried and step in RETRY_STEPS
                and (log is None or (provider, token) not in log.retried)
                and any(_retryable(s) for s in recorder.statuses)):
            retried = True
            if log is not None:
                log.retried.add((provider, token))
            await asyncio.sleep(RETRY_DELAY_SECONDS)
            continue
        if step == "token_probe" and result == NOT_A_BOARD and log is not None:
            log.not_a_board[provider] = log.not_a_board.get(provider, 0) + 1
            return ok
        note_attempt(step=step, provider=provider, token=token, address=address, result=result,
                     statuses=_distinct(recorder.statuses) or None, retried=retried or None)
        return ok


async def checked_fetch(
    fetcher: Any, adapter: Any, provider: str, domain: str, token: str, *, step: str = "fetch",
) -> Any:
    """``adapter.fetch`` with what it read recorded. Returns exactly what fetch returns; an exception
    is recorded and raised again. An empty read with a refusal or an outage behind it is
    ``unreachable``: the board was not read, which is not the same as a board with no openings."""
    recorder = _StatusRecorder(fetcher)
    try:
        postings = await adapter.fetch(recorder, domain, token)
    except Exception as exc:
        note_attempt(step=step, provider=provider, token=token, result=ERROR, error=type(exc).__name__,
                     statuses=_distinct(recorder.statuses) or None)
        try:
            exc._csg_logged = True          # type: ignore[attr-defined]
        except Exception:
            pass
        raise
    try:
        count = len(postings)
        if count:
            result = READ
        else:
            result = UNREACHABLE if any(_refused_or_down(s) for s in recorder.statuses) else EMPTY
            if result == UNREACHABLE:
                postings = _marked_unreadable(postings)
        total = getattr(postings, "reported_total", None)
        note_attempt(step=step, provider=provider, token=token, result=result, count=count,
                     board_total=total if isinstance(total, int) and total != count else None,
                     statuses=_distinct(recorder.statuses) or None)
    except Exception:
        pass            # what was read is returned as it came, whatever it was
    return postings


def _marked_unreadable(postings: Any) -> Any:
    """The same (empty) read, marked as not having been read. The caller still gets an empty list."""
    from ._common import Listing

    if isinstance(postings, Listing):
        postings.unreadable = True
        return postings
    return Listing(postings, unreadable=True)


def note_failure(step: str, provider: str, token: str, exc: BaseException, address: Optional[str] = None) -> None:
    """A board check that raised, when ``checked_verify`` did not already record it."""
    if getattr(exc, "_csg_logged", False):
        return
    note_attempt(step=step, provider=provider, token=token, address=address, result=ERROR,
                 error=type(exc).__name__)


def _distinct(statuses: list[int]) -> list[int]:
    return list(dict.fromkeys(statuses))[:4]


# --------------------------------------------------------------------------
# what a careers page shows without running its scripts
# --------------------------------------------------------------------------

_SCRIPT_SRC = re.compile(r"<(?:script|iframe)\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)", re.I)
_JOB_ID_PARAMS = ("gh_jid", "ashby_jid")


def _host(url: str, base: str) -> str:
    absolute = url if "://" in url or url.startswith("//") else f"https://{base}/{url.lstrip('/')}"
    return (urlparse(absolute if "://" in absolute else f"https:{absolute}").hostname or "").lower().removeprefix("www.")


# Job-board vendors with no adapter here. Each is matched only on an address the page itself
# carries (a link, a script, a frame), never guessed, and only to say what the page links.
UNSUPPORTED_VENDORS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.I)) for name, pattern in (
        ("iCIMS", r"(?:^|\.)icims\.com$"),
        ("Jobvite", r"(?:^|\.)jobvite\.com$"),
        ("Taleo", r"(?:^|\.)taleo\.net$"),
        ("SAP SuccessFactors", r"(?:^|\.)successfactors\.(?:com|eu)$"),
        ("Paylocity", r"^recruiting\.paylocity\.com$"),
        ("ADP", r"^(?:workforcenow|recruiting)\.adp\.com$"),
        ("Paycom", r"(?:^|\.)paycomonline\.net$"),
        ("JazzHR", r"(?:^|\.)applytojob\.com$"),
        ("Teamtailor", r"(?:^|\.)teamtailor\.com$"),
        ("Pinpoint", r"(?:^|\.)pinpointhq\.com$"),
        ("Dayforce", r"(?:^|\.)dayforcehcm\.com$"),
        ("Phenom", r"(?:^|\.)phenompeople\.com$"),
        ("Eightfold", r"(?:^|\.)eightfold\.ai$"),
        ("Avature", r"(?:^|\.)avature\.net$"),
        ("Comeet", r"(?:^|\.)comeet\.(?:co|com)$"),
        ("Paycor Recruiting", r"(?:^|\.)recruitingbypaycor\.com$"),
        ("Personio", r"^jobs\.personio\.(?:de|com)$"),
        ("Zoho Recruit", r"(?:^|\.)zohorecruit\.com$"),
    ))
_ADDRESS = re.compile(r"(?:href|src|action|data-src)\s*=\s*[\"']([^\"']+)", re.I)


def vendor_hints(body: str) -> list[dict[str, str]]:
    """Unsupported job-board vendors whose address the page itself carries, once each."""
    found: dict[str, str] = {}
    for address in _ADDRESS.findall(body or ""):
        host = (urlparse(address if "://" in address or address.startswith("//") else f"//{address}"
                         ).hostname or "").lower()
        if not host:
            continue
        for name, pattern in UNSUPPORTED_VENDORS:
            if name not in found and pattern.search(host):
                found[name] = host
    return [{"vendor": name, "host": host} for name, host in found.items()]


def page_signals(url: str, status: int, body: str, final_url: Optional[str] = None,
                 same_as: Optional[str] = None) -> dict[str, Any]:
    """Facts about one fetched page that say what could be read from it, kept small.
    ``same_as`` names the page already read that served this exact content."""
    own = (urlparse(final_url or url).hostname or "").lower().removeprefix("www.")
    hosts: list[str] = []
    for source in _SCRIPT_SRC.findall(body or ""):
        host = _host(source.strip(), own)
        if host and host != own and host not in hosts:
            hosts.append(host)
    hints = {param: (body or "").count(f"{param}=") for param in _JOB_ID_PARAMS if f"{param}=" in (body or "")}
    return {"step": "careers_scan", "url": url, "status": status, "bytes": len(body or ""),
            "final_host": own if final_url and final_url != url else None,
            "script_hosts": hosts[:MAX_HOSTS] or None, "job_id_params": hints or None,
            "same_as": same_as, "vendor_hints": vendor_hints(body)[:4] or None}


def record_page(url: str, status: int, body: Any, final_url: Optional[str] = None,
                same_as: Optional[str] = None) -> None:
    """Keep what a careers page showed. Never raises: a page this cannot read is simply not recorded."""
    try:
        note_page(**page_signals(url, status, body if status == 200 else "", final_url, same_as))
    except Exception:
        pass


# --------------------------------------------------------------------------
# the stored record
# --------------------------------------------------------------------------

# Where a board address was seen without the company's own site being read for it.
_ADDRESS_STEPS = ("careers_page", "cited_lead", "stored_board")
# A 4xx that says "no such board" (404, 410) names a board that does not exist, and a refusal or
# throttle (403, 429) is "unreachable". Any other 4xx (400, 401, 405, 422 ...) means something answered
# and rejected our request: the board may well exist, so it is shown as seen but not confirmed.
_NO_SUCH_BOARD = (404, 410)


def _rejected(statuses: list[int]) -> bool:
    return (any(400 <= s < 500 and s not in (403, 429) and s not in _NO_SUCH_BOARD for s in statuses)
            and not any(s in _NO_SUCH_BOARD for s in statuses))


def _candidate(log: Log, ats_result: Optional[tuple], ledger: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A board seen but not confirmed, worth showing a person. Never a guess that listed nothing:
    an empty board nobody linked proves nothing about the company."""
    stage = ((ledger or {}).get("stages") or {}).get("ats") or {}
    if ats_result:
        provider, token, detected_by = ats_result[0], ats_result[1], ats_result[2]
        status = stage.get("status")
        if detected_by == "token_probe" and status == "unproven":
            return {"provider": provider, "token": token, "detected_by": detected_by,
                    "state": "unproven_openings", "listed": stage.get("listed")}
        if detected_by == "cited_source":
            return {"provider": provider, "token": token, "detected_by": detected_by,
                    "state": "cited_empty" if status == "empty" else "cited_unproven"}
    for attempt in log.attempts:
        if attempt.get("step") not in _ADDRESS_STEPS:
            continue
        statuses = attempt.get("statuses") or []
        if attempt.get("result") == UNREACHABLE:
            state = "unreachable"
        elif attempt.get("result") == NOT_A_BOARD and _rejected(statuses):
            state = "rejected"
        else:
            continue
        return {"provider": attempt.get("provider"), "token": attempt.get("token"),
                "detected_by": attempt.get("step"), "state": state, "statuses": statuses or None}
    return None


def summarize(
    log: Log, *, ats_result: Optional[tuple], recorded_provider: Optional[str], ledger: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """The record kept in ``research_outcomes[KEY]``. No top-level ``status``, ``source_url`` or
    ``candidate``: other readers of ``research_outcomes`` look for those on field outcomes."""
    candidate = None if recorded_provider else _candidate(log, ats_result, ledger or {})
    # Whether detection itself found a board, before job discovery went on to other sources: the
    # one fact the run's "no ATS board found" counter is made of. Kept as a plain boolean so a
    # restarted run can count it from the record instead of guessing it from the provider.
    record: dict[str, Any] = {"version": VERSION, "board_detected": bool(ats_result),
                              "attempts": log.attempts, "pages": log.pages}
    hint = next(({**h, "page": page.get("url")} for page in log.pages
                 for h in page.get("vendor_hints") or []), None)
    if hint and not recorded_provider:
        record["ats_vendor_hint"] = hint
    if log.not_a_board:
        record["probes_not_a_board"] = dict(sorted(log.not_a_board.items()))
    if log.dropped:
        record["dropped"] = log.dropped
    if candidate:
        record["ats_candidate"] = candidate
    return record


def attach(company: Any, log: Log, *, ats_result: Optional[tuple], ledger: Optional[dict[str, Any]]) -> None:
    """Keep the record on the company. Evidence must never stop a run, so any failure here is dropped."""
    try:
        record = summarize(log, ats_result=ats_result, recorded_provider=getattr(company, "ats_provider", None),
                           ledger=ledger)
        company.research_outcomes = {**(company.research_outcomes or {}), KEY: record}
    except Exception:
        pass
