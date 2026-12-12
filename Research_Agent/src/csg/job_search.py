"""Grounded search for a company's open positions: the discovery source of last resort.

Used only when the company's own sources (an ATS board, its careers pages, what
research already reported) leave it with no verified opening, or too few. It asks
Gemini, with Google Search grounding, for the company's current openings and the
pages that list them. It adds no provider, key or search service: the call goes
through the same single ``GEMINI_API_KEY``, the shared admission queue
(``gemini_queue``: RPM pacing, quota pause) and the same usage tracking as every
other Gemini call, and it is made at most once per company
(``MAX_CALLS_PER_COMPANY``).

Nothing here decides whether a job is open. A reply is a list of *leads*: each is
checked by job discovery against the employer's own pages or board
(``jobs_discovery._validate_leads``). A lead is marked ``grounded`` only when its
address is among the sources Google's grounding metadata reports for this reply;
an address the search never returned is not evidence of anything.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .models import Company

STATUS_DONE = "done"            # a reply was read (it may hold no openings)
STATUS_EMPTY = "empty"          # a reply was read and named no opening
STATUS_BLOCKED = "quota"        # the shared queue or quota refused the call: try later
STATUS_ERROR = "error"          # the call or its reply failed
STATUS_OFF = "off"              # grounded search is switched off or unavailable

MAX_CALLS_PER_COMPANY = 1
MAX_LEADS = 25
# The same allowance the research stages get (``RESEARCH_ENRICH_TIMEOUT_SECONDS``): a grounded
# search reads several pages and can take minutes.
TIMEOUT_SECONDS = 300.0
# Off until a live trial has been approved: a deploy never starts paid calls by itself.
ENV_SWITCH = "RESEARCH_JOB_SEARCH"
# The most grounded searches one run may make, whatever the number of companies.
ENV_MAX_CALLS = "RESEARCH_JOB_SEARCH_MAX_CALLS"
DEFAULT_MAX_CALLS = 10
_ON = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Lead:
    """One opening, or one page listing openings, a search named."""
    title: str
    url: str
    location: Optional[str] = None
    employer: Optional[str] = None
    grounded: bool = False       # the address is among the reply's grounding sources

    def as_dict(self) -> dict[str, Any]:
        return {"title": self.title, "url": self.url, "location": self.location,
                "employer": self.employer, "grounded": self.grounded}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Lead":
        return cls(str(data.get("title") or ""), str(data.get("url") or ""), data.get("location"),
                   data.get("employer"), bool(data.get("grounded")))


@dataclass
class SearchResult:
    status: str
    leads: list[Lead] = field(default_factory=list)
    boards: list[str] = field(default_factory=list)     # job-board / careers addresses the reply named
    grounded_boards: list[str] = field(default_factory=list)   # those among the grounding sources
    sources: list[str] = field(default_factory=list)    # grounding sources, as real addresses
    calls: int = 0
    error: Optional[str] = None


# A searcher is what job discovery is handed. Production builds one with
# ``make_searcher``; tests hand in a stand-in, so no test can reach Gemini.
Searcher = Callable[..., Awaitable[SearchResult]]


def prompt_version() -> str:
    """A short fingerprint of the question this module asks. It changes whenever the prompt's
    wording does, so an answer to an older question is never taken for an answer to this one."""
    template = build_prompt(Company(domain="example.invalid", name="Example"), [], [])
    return hashlib.sha256(template.encode("utf-8")).hexdigest()[:12]


def search_key(company: Company) -> str:
    """What a stored answer was an answer *about*: the company's domain, its name and the
    prompt that was asked. An answer is reused only for the same key."""
    name = re.sub(r"[^a-z0-9]+", " ", (company.name or "").lower()).strip()
    return f"{(company.domain or '').strip().lower()}|{name}|{prompt_version()}"


def enabled() -> bool:
    """On only when asked for (``RESEARCH_JOB_SEARCH=true``)."""
    return os.environ.get(ENV_SWITCH, "false").strip().lower() in _ON


def build_prompt(company: Company, known_titles: list[str], lead_urls: list[str]) -> str:
    known = "\n".join(f"- {t}" for t in known_titles[:15]) or "- (none)"
    pages = "\n".join(f"- {u}" for u in lead_urls[:8]) or "- (none)"
    return (
        f"Find the open job positions that {company.name or company.domain} "
        f"(official website: https://{company.domain}) is hiring for right now.\n\n"
        "Search the company's own careers pages and the job board or applicant-tracking "
        "system it uses (for example Workday, UKG, iCIMS, Greenhouse, Lever, Ashby, "
        "SmartRecruiters), and job listings that name this exact company.\n\n"
        "Rules:\n"
        "- Report only openings you actually found on a page, with that page's real web "
        "address. Never write an address you did not find, and never invent an opening.\n"
        "- Only openings that are open now. Skip closed, filled, expired or very old listings.\n"
        f"- Only openings of {company.name or company.domain} itself, not a similarly named "
        "company, a parent or a customer.\n"
        "- Also give the address of the page where the company lists all its openings, if you found it.\n"
        f"- At most {MAX_LEADS} openings. If you find none, return an empty list.\n\n"
        f"Roles already reported for this company (find others, and the page for these):\n{known}\n\n"
        f"Pages already known:\n{pages}\n\n"
        "Reply with one JSON object and nothing after it:\n"
        '{"openings": [{"title": "", "url": "", "location": "", "employer": ""}], '
        '"job_board_urls": [""], "careers_page_url": ""}'
    )


def _canonical(url: Any) -> Optional[str]:
    from .discovery import research
    return research._normalize_grounding_url(url)


def parse_reply(data: dict[str, Any], grounded_urls: set[str], company: Company) -> tuple[list[Lead], list[str]]:
    """Leads and board addresses out of a reply. Anything without a usable title or
    address is dropped; ``grounded`` is set only for an address the search returned."""
    # A model's JSON is not always the shape asked for: an object where a list was named, a
    # number where an address was, a string for a list. Whatever is unusable is skipped.
    def listed(value: Any) -> list[Any]:
        return value if isinstance(value, list) else []

    def text(value: Any) -> Optional[str]:
        return value.strip() or None if isinstance(value, str) else None

    leads: list[Lead] = []
    seen: set[str] = set()
    for item in listed(data.get("openings") if isinstance(data, dict) else None)[: MAX_LEADS * 2]:
        if not isinstance(item, dict):
            continue
        title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip() if isinstance(item.get("title"), str) else ""
        url = text(item.get("url")) or ""
        canonical = _canonical(url)
        if not title or not canonical or len(title) > 160 or canonical in seen:
            continue
        seen.add(canonical)
        leads.append(Lead(title, url, text(item.get("location")), text(item.get("employer")),
                          canonical in grounded_urls))
        if len(leads) >= MAX_LEADS:
            break
    boards: list[str] = []
    named = data.get("job_board_urls") if isinstance(data, dict) else None
    other = data.get("careers_page_url") if isinstance(data, dict) else None
    for value in [*listed(named), other]:
        if isinstance(value, str) and _canonical(value) and value.strip() not in boards:
            boards.append(value.strip())
    return leads, boards[:8]


async def _generate(company: Company, prompt: str, run_id: Optional[str]) -> Any:
    """The one Gemini request, through the shared pool, queue and usage tracking."""
    from .discovery import research
    from .discovery.gemini_keys import GeminiKeyPool, make_gemini_client
    from .gemini_queue import generate_content_async
    from .usage_tracker import gemini_token_details, track

    pool = GeminiKeyPool.from_env()
    if not pool:
        raise RuntimeError(pool.exhausted_message())
    attempt = next(iter(pool.attempts()))
    client = make_gemini_client(attempt.key)

    async def send() -> Any:
        models = getattr(getattr(client, "aio", None), "models", None)
        if models is not None and hasattr(models, "generate_content"):
            return await models.generate_content(
                model=research._GEMINI_MODEL, contents=prompt, config=research._request_config())
        return await asyncio.to_thread(
            client.models.generate_content, model=research._GEMINI_MODEL, contents=prompt,
            config=research._request_config())

    try:
        with track("gemini", "job_discovery", run_id=run_id, domain=company.domain) as usage:
            response = await generate_content_async(
                send, call_kind="job_discovery", run_id=run_id, domain=company.domain,
                timeout_seconds=TIMEOUT_SECONDS)
            meta = getattr(response, "usage_metadata", None)
            if meta is not None:
                usage.set_tokens(prompt=getattr(meta, "prompt_token_count", None),
                                 completion=getattr(meta, "candidates_token_count", None),
                                 total=getattr(meta, "total_token_count", None))
                usage.token_details = gemini_token_details(meta)
            return response
    finally:
        aio = getattr(client, "aio", None)
        for closer in (getattr(aio, "aclose", None), getattr(client, "close", None)):
            if callable(closer):
                try:
                    result = closer()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    pass


async def search(
    company: Company, *, known_titles: list[str] | None = None, lead_urls: list[str] | None = None,
    run_id: Optional[str] = None,
    generate: Optional[Callable[[Company, str, Optional[str]], Awaitable[Any]]] = None,
) -> SearchResult:
    """One grounded search for the company's openings. Never raises: a refusal by the
    quota queue is ``quota`` (try again later), any other failure ``error``."""
    from .discovery import research
    from .gemini_queue import GeminiQuotaBlocked, GeminiRetryLater

    if not enabled():
        return SearchResult(STATUS_OFF, error=f"{ENV_SWITCH} is off")
    prompt = build_prompt(company, known_titles or [], lead_urls or [])
    try:
        response = await (generate or _generate)(company, prompt, run_id)
    except (GeminiQuotaBlocked, GeminiRetryLater) as exc:
        return SearchResult(STATUS_BLOCKED, calls=1, error=f"{type(exc).__name__}: {exc}"[:300])
    except Exception as exc:
        return SearchResult(STATUS_ERROR, calls=1, error=f"{type(exc).__name__}: {exc}"[:300])

    text = (getattr(response, "text", "") or "").strip()
    if not text:
        return SearchResult(STATUS_ERROR, calls=1, error="the search returned no text")
    try:
        data = research._extract_json_object(text)
    except (json.JSONDecodeError, ValueError):
        return SearchResult(STATUS_ERROR, calls=1, error="the search reply held no JSON object")

    if not isinstance(data, dict):
        return SearchResult(STATUS_ERROR, calls=1, error="the search reply was not a JSON object")
    try:
        cited = research._extract_gemini_grounding_urls(response)
        resolved = await asyncio.to_thread(research._resolve_grounding_urls, set(cited))
        real = {resolved.get(c, original) for c, original in cited.items()}
        grounded = {c for c in (_canonical(u) for u in real) if c}
        leads, boards = parse_reply(data, grounded, company)
    except Exception as exc:       # a reply this module cannot read is a failed search, not a crash
        return SearchResult(STATUS_ERROR, calls=1, error=f"the search reply could not be read: {type(exc).__name__}"[:300])
    return SearchResult(STATUS_DONE if (leads or boards) else STATUS_EMPTY, leads=leads, boards=boards,
                        grounded_boards=[b for b in boards if _canonical(b) in grounded],
                        sources=sorted(real)[:20], calls=1)


def make_searcher(run_id: Optional[str] = None) -> Optional[Searcher]:
    """The searcher production hands to job discovery, or None when the single
    Gemini key is not configured or the switch is off."""
    from .discovery.gemini_keys import GeminiKeyPool

    if not enabled() or not GeminiKeyPool.from_env():
        return None
    try:
        budget = max(0, int(os.environ.get(ENV_MAX_CALLS, DEFAULT_MAX_CALLS)))
    except ValueError:
        budget = DEFAULT_MAX_CALLS
    spent = 0

    async def searcher(company: Company, *, known_titles: list[str] | None = None,
                       lead_urls: list[str] | None = None) -> SearchResult:
        nonlocal spent
        if spent >= budget:
            return SearchResult(STATUS_BLOCKED, error=f"this run's grounded job search budget ({budget} calls) is spent")
        spent += 1
        return await search(company, known_titles=known_titles, lead_urls=lead_urls, run_id=run_id)

    return searcher
