"""Read the pages high-value claims cite and record what each one says.

Grounded research gives a claim a URL and a sentence in the model's own words.
This module fetches the URL and checks the claim against the page itself. It
only annotates evidence (``page_check``); it never creates a claim, never
changes a field's status or value, and never accepts a rejected one. No model
and no paid provider is involved.

Fetching goes through the official-site crawler's guarded client (public
addresses only, redirects revalidated, bounded bodies), obeys robots.txt,
fetches each URL once and stops at a page and time budget per company.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from .urls import safe_urlparse as urlparse

from . import claim_matching as cm
from . import evidence_strength, freshness, job_intelligence, research_fields
from .aliases import rebrand_alias, stored_aliases
from .discovery import site_profile
from .discovery.research import _source_quality_tier
from .models import Company, JobPosting
from .text_signals import role_text

logger = logging.getLogger(__name__)

VERSION = "page-confirm-v2"
# Checked in this order, so a tight budget is spent on what matters most.
PRIORITY: tuple[tuple[str, ...], ...] = (
    ("leadership", "founders"),
    ("official_website", "legal_name", "headquarters", "parent_company"),
    ("funding", "total_funding", "funding_rounds", "revenue", "arr"),
    ("employee_range",),
    ("open_roles", "hiring_trends", "hiring_service_fit"),
    ("technology_stack",),
)
FIELDS = tuple(name for group in PRIORITY for name in group)
_PEOPLE = ("leadership", "founders")
_ACCEPTED = (research_fields.ACCEPTED, "carried_forward")

MAX_PAGES = 24
TIME_BUDGET_SECONDS = 60.0
PAGE_TIMEOUT_SECONDS = 15.0
RECHECK_AFTER = timedelta(days=7)
RETRY_UNREAD_AFTER = timedelta(days=1)
_HOLDS_ENOUGH = ("technology_stack",)

_ATS_HOSTS = ("greenhouse.io", "ashbyhq.com", "lever.co", "workable.com", "myworkdayjobs.com",
              "smartrecruiters.com", "bamboohr.com", "rippling.com", "oraclecloud.com")
# A technology in a job description counts only where it is asked for.
_REQUIREMENT = re.compile(
    r"\b(?:experience|proficien\w+|knowledge|familiar\w*|expertise|skill\w*|years|hands[- ]on|we use"
    r"|our (?:tech(?:nology)? )?stack|built (?:with|on|in))\b", re.I)
_CHALLENGE = ("just a moment", "cf-chl", "captcha", "enable javascript and cookies", "access denied")


def new_fetcher() -> Any:
    return site_profile.SafeSiteFetcher()


@dataclass(frozen=True)
class PageRead:
    final_url: str
    status: int = 0
    document: Optional[cm.Document] = None
    failure: str = ""


class PageReader:
    """Fetches each URL once; robots rules once per host."""

    def __init__(self, fetcher: Any = None, *, page_timeout: float = PAGE_TIMEOUT_SECONDS) -> None:
        self._own = fetcher is None
        self.fetcher = fetcher or new_fetcher()
        self.page_timeout = page_timeout
        self.cache: dict[str, asyncio.Task] = {}
        self._robots: dict[str, asyncio.Task] = {}
        self.requests = 0

    async def __aenter__(self) -> "PageReader":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for task in (*self.cache.values(), *self._robots.values()):
            if not task.done():
                task.cancel()
        if self._own:
            await self.fetcher.__aexit__(None, None, None)

    def read(self, url: str) -> asyncio.Task:
        task = self.cache.get(url)
        if task is None or task.cancelled():
            task = self.cache[url] = asyncio.ensure_future(self._read(url))
        return task

    async def _rules(self, scheme: str, host: str) -> list[tuple[str, bool]]:
        page = await self.fetcher.fetch(f"{scheme}://{host}/robots.txt",
                                        max_bytes=site_profile.MAX_ROBOTS_BYTES)
        self.requests += 1
        return site_profile._robots_rules(page.body) if page.status == 200 else []

    async def _allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        task = self._robots.get(parsed.netloc)
        if task is None or task.cancelled():
            task = self._robots[parsed.netloc] = asyncio.ensure_future(
                self._rules(parsed.scheme or "https", parsed.netloc))
        return site_profile._robots_allows(await asyncio.shield(task), parsed.path or "/")

    async def _read(self, url: str) -> PageRead:
        try:
            return await asyncio.wait_for(self._fetch(url), self.page_timeout)
        except asyncio.TimeoutError:
            return PageRead(url, failure="timeout")
        except Exception as exc:  # one source never breaks a company
            return PageRead(url, failure=f"fetch_error: {type(exc).__name__}")

    async def _fetch(self, url: str) -> PageRead:
        if not await self._allowed(url):
            return PageRead(url, failure="blocked_by_robots")
        page = await self.fetcher.fetch(url)
        self.requests += 1
        final = page.url or url
        if page.error:
            return PageRead(final, page.status, failure=page.error.split(":")[0])
        if page.status != 200:
            return PageRead(final, page.status, failure=f"http_{page.status}")
        document = cm.read_document(final, page.body, truncated=page.truncated)
        if len(document.text) < 1500 and any(m in (page.body or "").lower() for m in _CHALLENGE):
            return PageRead(final, page.status, failure="bot_challenge")
        if not document.blocks:
            return PageRead(final, page.status, failure="no_readable_text")
        return PageRead(final, page.status, document=document)


# --- claims ------------------------------------------------------------------------

def _units(item: dict[str, Any], field: str) -> list[tuple[str, Any]]:
    """The separately checkable values of one evidence claim, with their ids."""
    claim = item.get("claim")
    if isinstance(claim, dict) and field in claim:
        claim = claim[field]
    if field in _PEOPLE and isinstance(claim, dict) and "founders" in claim:
        claim = claim["founders"]
    elements = claim if isinstance(claim, list) else [claim]
    units = []
    for element in elements:
        atoms = sorted(evidence_strength._claim_atoms(element))
        if atoms:
            units.append((atoms[0], element))
    return units


def _match(field: str, value: Any, document: cm.Document, subject: cm.Subject) -> cm.Verdict:
    if field in _PEOPLE:
        if isinstance(value, dict):
            return cm.match_person(document, subject, str(value.get("name") or ""),
                                   str(value.get("title") or ("founder" if field == "founders" else "")))
        return cm.match_person(document, subject, str(value), "founder" if field == "founders" else "")
    if field == "official_website":
        return cm.match_website(document, subject, str(value))
    if field == "legal_name":
        return cm.match_legal_name(document, subject, str(value))
    if field == "headquarters":
        return cm.match_headquarters(document, subject, value)
    if field == "parent_company":
        if isinstance(value, dict):
            value = value.get("name") or next(iter(value.values()), "")
        return cm.match_parent(document, subject, str(value))
    if field in ("funding", "total_funding", "funding_rounds", "revenue", "arr"):
        kind = "revenue" if field in ("revenue", "arr") else "funding"
        return cm.match_money(document, subject, str(value), kind)
    if field == "employee_range":
        return cm.match_headcount(document, subject, value)
    if field == "open_roles":
        return cm.match_role_title(document, subject, str(value))
    if field == "technology_stack":
        return cm.match_technology(document, subject, str(value))
    return cm.match_statement(document, subject, str(value))


def _from_postings(field: str, value: Any, postings: list[JobPosting]) -> Optional[tuple[str, str, str]]:
    """What the employer's own current postings, already read, establish:
    (posting url, reason, excerpt)."""
    text = " ".join(str(value).split())
    if field == "open_roles":
        for p in postings:
            if " ".join((p.title or "").split()).lower() == text.lower() and p.url:
                return p.url, "listed as a current posting on the employer's job source", p.title
    if field == "technology_stack" and len(text) >= 3:
        pattern = cm.technology_pattern(text)
        technical = [p for p in postings if p.url and job_intelligence._technical(p)]
        titled = [p for p in technical if pattern.search(p.title or "")]
        asked = [p for p in technical if any(
            pattern.search(line) and _REQUIREMENT.search(line)
            for line in re.split(r"(?<=[.!?;])\s+|\n|\u2022", role_text(p.description or "")))]
        if titled or asked:
            found = (titled or asked)[0]
            return found.url, "asked for in the employer's own current technical postings", found.title
    return None


# --- one company -------------------------------------------------------------------

def _subject_for(company: Company, aliases: Iterable[str]) -> Callable[[str], cm.Subject]:
    aliases = [a.lower() for a in aliases]
    extra = [a.split(".")[0].capitalize() for a in aliases]
    trading = (company.research_outcomes or {}).get("trading_name") or {}
    if trading.get("status") in _ACCEPTED and isinstance(trading.get("value"), str):
        extra.append(trading["value"])
    names = cm.company_names(company.name, company.domain, extra)
    token = (company.ats_token or "").lower()

    def subject(url: str) -> cm.Subject:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        own_site = any(site_profile._host_allowed(host, d) for d in (company.domain, *aliases))
        segments = [s.lower() for s in parsed.path.split("/") if s]
        own_board = bool(token) and any(host.endswith(h) for h in _ATS_HOSTS) and (
            token in segments[:2] or host.split(".")[0] == token
            or token.startswith(f"{host}/"))   # an Oracle board's token is "host/site"
        tier = 1 if own_site or own_board else _source_quality_tier(url, company.domain, set(aliases))
        return cm.Subject(names=names, domain=company.domain, controlled=own_site or own_board, tier=tier)

    return subject


async def _aliases(company: Company, reader: PageReader, budget: float) -> list[str]:
    """A rebrand proven by the company's own home page redirect."""
    known = stored_aliases(company)
    if known:
        return known
    task = reader.read(f"https://{company.domain}")
    await asyncio.wait([task], timeout=budget)
    if not task.done() or task.cancelled() or task.result().document is None:
        return []
    home = task.result()
    alias = rebrand_alias(company.domain, company.name, home.final_url, home.document.html)
    return [alias] if alias else []


def _targets(company: Company) -> list[tuple[str, dict[str, Any]]]:
    outcomes = company.research_outcomes or {}
    found = []
    for order, field in enumerate(FIELDS):
        if (outcomes.get(field) or {}).get("status") not in _ACCEPTED:
            continue
        for item in company.research_evidence:
            if not isinstance(item, dict) or item.get("field") != field or item.get("informational"):
                continue
            if item.get("verification_method") == site_profile.SOURCE_NAME:
                continue  # already read from the page it cites
            found.append((order, item.get("source_tier") or 4, len(found), field, item))
    return [(field, item) for *_, field, item in sorted(found, key=lambda row: row[:3])]


def _fresh(item: dict[str, Any], units: list[tuple[str, Any]], now: datetime) -> bool:
    check = item.get("page_check") or {}
    if check.get("version") != VERSION or check.get("source_url") != item.get("source_url"):
        return False
    if {v.get("id") for v in check.get("values") or []} != {evidence_strength.value_id(a) for a, _ in units}:
        return False
    try:
        checked = datetime.fromisoformat(str(check.get("checked_at")))
    except ValueError:
        return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    if check.get("result") == cm.NOT_ATTEMPTED:
        return False
    limit = RETRY_UNREAD_AFTER if check.get("result") == cm.UNAVAILABLE else RECHECK_AFTER
    return now - checked < limit


def _overall(results: list[str]) -> str:
    if cm.CONTRADICTED in results:
        return cm.CONTRADICTED
    if all(r == cm.CONFIRMED for r in results):
        return cm.CONFIRMED
    if cm.CONFIRMED in results:
        return "partly_confirmed"
    for result in (cm.NOT_STATED, cm.IRRELEVANT):
        if all(r in (cm.NOT_STATED, cm.IRRELEVANT) for r in results) and result in results:
            return result
    for result in (cm.STATED_HISTORICAL, cm.STATED_UNDATED, cm.LOW_AUTHORITY, cm.INCONCLUSIVE,
                   cm.UNAVAILABLE, cm.NOT_ATTEMPTED):
        if result in results:
            return result
    return cm.INCONCLUSIVE


def _check(field: str, item: dict[str, Any], page: Optional[PageRead], unread: str,
           subject_for: Callable[[str], cm.Subject], postings: list[JobPosting],
           now: datetime) -> dict[str, Any]:
    url = item.get("source_url")
    final = page.final_url if page else None
    subject = subject_for(final or str(url))
    claim = item.get("claim")
    # A person's excerpt is kept only beside a single named, titled record, which
    # the snapshot privacy rules keep or remove as a whole.
    keep_excerpt = field not in _PEOPLE or (isinstance(claim, dict) and {"name", "title"} <= set(claim))
    document = page.document if page else None
    dates = (freshness.page_dates(final or str(url), document.blocks, document.meta, document.structured,
                                  document.heading) if document else None)
    values = []
    for atom, value in _units(item, field):
        row: dict[str, Any] = {"id": evidence_strength.value_id(atom)}
        excerpt = ""
        posted = _from_postings(field, value, postings)
        currency = freshness.assess(field, value, now=now, url=final or url,
                                    current_posting=bool(posted))
        if posted:
            row.update(result=cm.CONFIRMED, confirmed_by_url=posted[0], reason=posted[1])
            excerpt = posted[2]
        elif page is None:
            row.update(result=cm.NOT_ATTEMPTED if unread != "no_source_url" else cm.NOT_STATED,
                       reason=unread)
        elif page.document is None:
            row.update(result=cm.UNAVAILABLE, reason=page.failure)
        else:
            verdict = _match(field, value, page.document, subject)
            result, reason = verdict.result, verdict.reason
            excerpt = verdict.excerpt
            currency = freshness.assess(
                field, value, now=now, url=final or url, dates=dates, passage=verdict.passage,
                company_controlled=subject.controlled)
            if currency.kind == freshness.CURRENT_STATE:
                when = currency.dated.isoformat() if currency.dated else None
                if result == cm.CONFIRMED and currency.currency == freshness.HISTORICAL:
                    result, reason = cm.STATED_HISTORICAL, (
                        f"stated only as of {when} ({currency.basis}); too old to confirm a present claim")
                elif result == cm.CONFIRMED and currency.currency == freshness.UNKNOWN:
                    result, reason = cm.STATED_UNDATED, "the page states it but gives no date"
                elif result == cm.CONTRADICTED and currency.currency == freshness.HISTORICAL \
                        and not verdict.lasting:
                    result, reason = cm.INCONCLUSIVE, (
                        f"a page dated {when} disagrees; it cannot say what is true now")
            if subject.tier > 3 and result in (cm.CONFIRMED, cm.STATED_HISTORICAL, cm.STATED_UNDATED):
                result, reason = cm.LOW_AUTHORITY, "the page states it, but the publisher is not authoritative"
            elif subject.tier > 3 and result == cm.CONTRADICTED:
                result, reason = cm.INCONCLUSIVE, "a page from an unclassified publisher disagrees"
            row.update(result=result, reason=reason)
        row.update(currency.payload())
        if excerpt and keep_excerpt and (field not in _PEOPLE or row["result"] in (
                cm.CONFIRMED, cm.STATED_HISTORICAL, cm.STATED_UNDATED)):
            row["excerpt"] = excerpt
        values.append(row)
    # Job lists change and are often drawn by scripts: a page that shows none
    # of the claimed roles cannot show which of them are missing.
    if field == "open_roles" and not any(v["result"] == cm.CONFIRMED and "confirmed_by_url" not in v
                                         for v in values):
        for row in values:
            if row["result"] == cm.NOT_STATED:
                row.update(result=cm.INCONCLUSIVE, reason="the page's job list could not be read")
    overall = _overall([v["result"] for v in values])
    reason = next((v["reason"] for v in values if v["result"] == overall), values[0]["reason"])
    return {
        "version": VERSION, "checked_at": now.isoformat(), "source_url": url,
        "final_url": final, "redirected": bool(final and final.rstrip("/") != str(url).rstrip("/")),
        "http_status": page.status if page else None,
        "publisher_tier": subject.tier, "result": overall,
        **({"page_published": dates.published.isoformat(), "published_from": dates.published_from}
           if dates and dates.published else {}),
        **({"page_modified": dates.modified.isoformat(), "modified_from": dates.modified_from}
           if dates and dates.modified else {}),
        "reason": reason, "values": values,
    }


async def confirm_company(
    company: Company, reader: PageReader, *, postings: Iterable[JobPosting] = (),
    aliases: Optional[Iterable[str]] = None, now: Optional[datetime] = None,
    max_pages: int = MAX_PAGES, time_budget: float = TIME_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Annotate the company's high-value evidence with what its pages say."""
    now = now or datetime.now(timezone.utc)
    postings = list(postings)
    started = time.monotonic()
    if aliases is None:
        aliases = await _aliases(company, reader, time_budget) if _targets(company) else []
    aliases = sorted(aliases)
    subject_for = _subject_for(company, aliases)
    pending: list[tuple[str, dict[str, Any]]] = []
    wanted: list[str] = []
    reused = 0
    for field, item in _targets(company):
        units = _units(item, field)
        if not units:
            continue
        if _fresh(item, units, now):
            reused += 1
            continue
        pending.append((field, item))
        url = str(item.get("source_url") or "")
        needs_page = not all(_from_postings(field, value, postings) for _, value in units)
        if needs_page and url.startswith(("http://", "https://")) and url not in wanted:
            wanted.append(url)

    chosen = wanted[:max_pages]
    tasks = {url: reader.read(url) for url in chosen}
    if tasks:
        remaining = max(0.0, time_budget - (time.monotonic() - started))
        await asyncio.wait(tasks.values(), timeout=remaining)
    pages: dict[str, PageRead] = {}
    for url, task in tasks.items():
        if task.done() and not task.cancelled():
            pages[url] = task.result()
        else:
            task.cancel()

    for field, item in pending:
        url = str(item.get("source_url") or "")
        page = pages.get(url)
        if page is not None:
            unread = ""
        elif not url.startswith(("http://", "https://")):
            unread = "no_source_url"
        elif url in chosen:
            unread = "time_budget_spent"
        elif url in wanted:
            unread = "page_budget_spent"
        else:
            unread = "not_needed"
        check = _check(field, item, page, unread, subject_for, postings, now)
        previous = item.get("page_check") or {}
        if {k: v for k, v in previous.items() if k != "checked_at"} \
                != {k: v for k, v in check.items() if k != "checked_at"}:
            item["page_check"] = check

    report = summarize(company)
    report.update({
        "version": VERSION, "checked_at": now.isoformat(), "aliases": aliases,
        "pages_requested": len(pages), "pages_over_budget": len(wanted) - len(pages),
        "checks_reused": reused, "seconds": round(time.monotonic() - started, 1),
    })
    outcomes = dict(company.research_outcomes or {})
    outcomes["_page_confirmation"] = report
    company.research_outcomes = outcomes
    _refresh_summary(company)
    return report


def summarize(company: Company) -> dict[str, Any]:
    """Counts by claim grade and check result; field names only, no values."""
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    grades = {grade: 0 for grade in evidence_strength.CLAIM_GRADES}
    fields: dict[str, dict[str, int]] = {}
    results: dict[str, int] = {}
    failures: dict[str, int] = {}
    currency: dict[str, int] = {}
    for field in FIELDS:
        outcome = outcomes.get(field) or {}
        if outcome.get("status") not in _ACCEPTED:
            continue
        evidence = evidence_strength._field_evidence(data, field, outcome)
        found = evidence_strength.claim_grades(data, field, outcome, evidence)
        if found:
            fields[field] = {}
            for grade in found.values():
                grades[grade] += 1
                fields[field][grade] = fields[field].get(grade, 0) + 1
        for item in evidence:
            for value in (item.get("page_check") or {}).get("values") or []:
                results[value["result"]] = results.get(value["result"], 0) + 1
                if value.get("currency"):
                    currency[value["currency"]] = currency.get(value["currency"], 0) + 1
                if value["result"] != cm.CONFIRMED:
                    failures[value["reason"]] = failures.get(value["reason"], 0) + 1
    return {
        "claim_grades": grades, "fields": fields, "check_results": results, "currency": currency,
        "failure_reasons": dict(sorted(failures.items(), key=lambda kv: -kv[1])[:12]),
        "contradicted_fields": sorted(f for f, g in fields.items() if g.get("contradicted")),
        "fields_with_unsupported_values": sorted(f for f, g in fields.items() if g.get("unsupported")),
    }


def _refresh_summary(company: Company) -> None:
    """Keep the research summary's strong/weak split in step with the grades."""
    summary = (company.research_outcomes or {}).get("_summary")
    if not isinstance(summary, dict) or "evidence_strength" not in summary:
        return
    data = company.model_dump(mode="json")
    strength = {f: evidence_strength.accepted_field_strength(data, f) for f in summary["evidence_strength"]}
    strong = sorted(f for f, s in strength.items() if s in evidence_strength.SUPPORTED_CLASSES)
    counts = dict(summary.get("counts") or {})
    counts.update(strong_evidence=len(strong), weak_evidence=len(strength) - len(strong))
    company.research_outcomes["_summary"] = {
        **summary, "evidence_strength": strength, "strong_fields": strong,
        "weak_fields": sorted(set(strength) - set(strong)), "counts": counts,
    }


async def confirm_once(company: Company, **options: Any) -> Optional[dict[str, Any]]:
    """``confirm_safely`` with a reader of its own, for single-company callers."""
    async with PageReader() as reader:
        return await confirm_safely(company, reader, **options)


async def confirm_safely(company: Company, reader: PageReader, **options: Any) -> Optional[dict[str, Any]]:
    """Never fails the caller: unread claims simply stay grounded-only."""
    try:
        return await confirm_company(company, reader, **options)
    except Exception:
        logger.warning("Page confirmation failed for %s", company.domain, exc_info=True)
        return None
