"""Whether a discovered company is one CSG can sell to, asked before anything is paid for it.

CSG recruits software, data, cloud, security and similar IT roles. A company outside technology is still a customer when
it hires such people (an insurer, a logistics firm and an aircraft maker are qualified prospects), so its industry never
decides alone. A company is left out only when

* something says its business is another one: the model that read the search results, its LinkedIn page, or its own front
  page, and that front page names no software of its own; and
* its openings cannot make it a prospect: no search result that named it is an open IT job, and the ordinary job
  discovery, run on a copy (``research_gate.look``: no model, no paid search), confirms no opening, or only openings
  that scoring puts below Tier C whatever research finds (``research_gate.ceiling``).

A careers page that refused us, or was not read to the end, is no proof that nobody is hired there
(``research_gate.unread``): then the company is left out only when its own front page AND the search or LinkedIn both say
it is another business, and is researched as usual otherwise.

Scoring decides, so no practice area is forgotten: a food company hiring for the operations roles CSG also places stays.
A company that plain searches found (``discovery/serper_search.py``) is also left out when its own front page says it is
an IT consultancy, an agency or a managed service provider: the rule that search already applies to its results.

Nothing is stored about a company that is left out, so a later run may find it again once it hires. The run names it
with the reason (``stats.left_out_by_fit``). On when Serper finds the companies, otherwise off unless
``RESEARCH_DISCOVERY_CHECK_FIT=true``.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from html import unescape
from typing import Any, Optional

from .config import Config
from .models import Company

SWITCH = "RESEARCH_DISCOVERY_CHECK_FIT"
CONCURRENCY = 6
FRONT_SECONDS = 25.0
JOBS_SECONDS = 170.0            # a careers page drawn by script takes a browser

OTHER_INDUSTRY = "other_industry"
IT_SERVICES = "it_services"
NOTHING_CONFIRMED = "no open job could be confirmed"
NOT_READ = "its job pages could not be read completely"

# What a front page says of a business that is not technology. It only leads to a look at the openings.
_OTHER = re.compile(
    r"\b(?:engineering (?:firm|consultants?)|civil engineer\w*|surveying|(?:general|electrical|mechanical|roofing) contractors?"
    r"|construction (?:company|firm|services)|architecture firm|law firm|attorneys|accounting firm|cpa firm"
    r"|manufactur(?:er|ers|es|ing)|restaurants?|brewery|beverages?|foods?|hospitals?|chiropractic|physical therapy"
    r"|dental (?:practice|care)|clinics?|real estate (?:company|brokerage|developer)|property management company|trucking"
    r"|freight (?:company|carrier)|truck bod(?:y|ies)|trailers|warehouse services|protective equipment|\w*pharmaceuticals?"
    r"|apparel|furniture|utility company|electric (?:cooperative|membership)|hotels?|airline|dealership|batter(?:y|ies)"
    r"|logistics (?:company|services)|plant lighting)\b", re.I)
_SOFTWARE = re.compile(
    r"\b(?:software|saas|paas|cloud|cyber ?security|platforms?|apps?|ai|artificial intelligence|machine learning|fintech|apis?"
    r"|tech(?:nology)? company|robot\w*|automation|digital|data(?! cent)|analytics|iot)\b", re.I)
# A consultancy that sells another vendor's product, beside the wording the search already knows.
_SERVICES = re.compile(
    r"\b(?:Microsoft|Salesforce|SAP|Oracle|Dynamics|NetSuite|ServiceNow|Databricks|Snowflake|AWS|Workday|WordPress|Drupal"
    r"|Adobe|Atlassian)\b[^.|]{0,40}\b(?:partner|consult\w+|implementation|agency|reseller|experts)\b"
    r"|\b(?:consulting|implementation) partner\b|\bcustom (?:\w+ ){0,2}app (?:design|development)\b|\bstaff augmentation\b"
    r"|\bdigital transformation company\b|\boutsourcing (?:for|solutions|services|company)\b", re.I)
# An opening that is IT work in any company. "Engineer" alone, or a systems or automation engineer, is not: a factory has those.
_IT_WORK = re.compile(
    r"\b(?:software|firmware|dev ?ops|devsecops|mlops|sre|site reliability|programmer|cyber ?security|information security"
    r"|machine learning|scrum master|technical product (?:manager|owner)|full[- ]?stack|front[- ]?end|back[- ]?end"
    r"|(?<!business )(?<!land )(?<!training )(?<!estate )(?<!curriculum )developers?"
    r"|(?:cloud|data(?! cent)|database|network|platform|security|web|mobile|applications?|it|information|qa|erp|sap|salesforce|ai|ml"
    r"|java|python|\.net|embedded|infrastructure|solutions|enterprise)(?:[ /&-]+\w+){0,2} "
    r"(?:engineers?|architects?|administrators?|scientists?|analysts?))\b", re.I)


@dataclass(frozen=True)
class Misfit:
    code: str                       # OTHER_INDUSTRY | IT_SERVICES
    reason: str
    url: Optional[str] = None
    excerpt: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in (("code", self.code), ("reason", self.reason), ("url", self.url),
                                  ("excerpt", self.excerpt)) if v}


def enabled(plain: bool) -> bool:
    """``plain``: plain searches (Serper) find the companies of this run."""
    value = os.environ.get(SWITCH, "").strip().lower()
    return plain if not value else value not in ("0", "false", "no", "off")


def it_opening(cfg: Config, title: str) -> bool:
    """Whether a job title by itself says the work is software, data, cloud, security or other IT."""
    return bool(_IT_WORK.search(title or "")) and any(k != "non_tech_ops" for k in cfg.classify(title))


def front(page: Any) -> str:
    """The title and description a front page gives of itself."""
    body = getattr(page, "body", "") or ""
    if getattr(page, "status", None) != 200 or not body:
        return ""
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    said = [title[1] if title else ""]
    for tag in re.findall(r"<meta\b[^>]*>", body, re.I):
        if re.search(r"(?:name|property)\s*=\s*[\"'](?:og:)?(?:description|title)[\"']", tag, re.I):
            text = re.search(r"\bcontent\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", tag, re.I)
            said += [text[1] or text[2] or ""] if text else []
    plain = (re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip() for s in said)
    return " | ".join(dict.fromkeys(s for s in plain if s))[:800]


def another_business(candidate: Any, text: str) -> list[str]:
    """What says that the company's business is not technology: its own front page, and the search or LinkedIn."""
    if _SOFTWARE.search(text):
        return []
    hit, told = _OTHER.search(text), getattr(candidate, "other_industry", None)
    return [*([f"its own site: {hit[0]}"] if hit else []), *([told] if told else [])]


def sells_it_services(text: str) -> bool:
    from .discovery.serper_search import _IT_SERVICES

    return bool(_IT_SERVICES.search(text) or _SERVICES.search(text))


async def _hopeless(company: Company) -> Optional[tuple[str, bool]]:
    """Why its openings cannot make the company a prospect, and whether its job pages were read completely; None when
    they can."""
    from . import db, research_gate

    cfg, checked, result = await research_gate.look(company)
    current = [p for p in result.postings if db.is_validated_current_posting(p)]
    complete = research_gate.unread(result, checked) is None
    if not current:
        return NOTHING_CONFIRMED, complete
    checked.hiring_signal = result.hiring_signal
    if research_gate.ceiling(cfg, checked, current, lambda _company, _field: False, db.utcnow()) != "D":
        return None
    suited = sum(bool(p.practice_areas) for p in current)
    return f"{suited} of its {len(current)} open jobs {'is' if suited == 1 else 'are'} in a field CSG recruits for", complete


async def _judge(fetcher: Any, cfg: Config, candidate: Any) -> Optional[Misfit]:
    from .discovery.base import SERPER_SEARCH

    async def read(url: str) -> Any:
        return await asyncio.wait_for(fetcher.fetch(url), FRONT_SECONDS)

    page, text = None, ""
    for url in (f"https://{candidate.domain}", f"https://www.{candidate.domain}"):
        try:
            page = await read(url)
        except Exception:
            continue
        text = front(page)
        if text or getattr(page, "status", 0):
            break
    shown = {"url": getattr(page, "url", None), "excerpt": text[:300]} if text else {}
    if getattr(candidate, "source", None) == SERPER_SEARCH and sells_it_services(text):
        return Misfit(IT_SERVICES, "an IT services or consulting firm", **shown)
    other = another_business(candidate, text)
    if not other or it_opening(cfg, getattr(candidate, "technical_opening", None) or ""):
        return None
    try:
        jobs = await asyncio.wait_for(_hopeless(Company(domain=candidate.domain, name=candidate.name)), JOBS_SECONDS)
    except asyncio.TimeoutError:
        jobs = NOTHING_CONFIRMED, False
    if jobs is None or (not jobs[1] and len(other) < 2):
        return None
    why = "; ".join([f"not a technology company ({', '.join(other)})", jobs[0], *([] if jobs[1] else [NOT_READ])])
    return Misfit(OTHER_INDUSTRY, why, **shown)


async def screen(candidates: list[Any], cfg: Config, fetcher: Any = None) -> dict[str, Misfit]:
    """domain -> why it is left out. Never raises; a company whose check broke is kept."""
    if not candidates:
        return {}
    own = fetcher is None
    if own:
        from .discovery import site_profile

        fetcher = site_profile.SafeSiteFetcher(max_concurrency=CONCURRENCY)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(candidate: Any) -> tuple[str, Optional[Misfit]]:
        async with gate:
            try:
                return candidate.domain, await _judge(fetcher, cfg, candidate)
            except Exception as exc:
                print(f"  [WARN] fit check for {candidate.domain} stopped: {type(exc).__name__}: {exc}")
                return candidate.domain, None

    try:
        found = await asyncio.gather(*(one(c) for c in candidates))
        return {domain: why for domain, why in found if why}
    finally:
        if own:
            try:
                await fetcher.__aexit__(None, None, None)
            except Exception:
                pass
