"""A bought company whose careers page sends applicants to its owner's board.

The owner's board is not this company's board: most of its openings are the
owner's. So it is used only when two things hold -- research or the company's
own site names that organisation as the parent, and this company's own careers
page links to it -- and then only openings that name this company are counted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional
from .urls import safe_urlparse as urlparse

from . import ats
from .job_links import anchors, is_listing_link
from .models import Company, JobPosting

DETECTED_BY = "parent_board"
_MAX_CAREERS_PAGES = 4
_MAX_OFFSITE_PAGES = 3
_LINK_WORDS = re.compile(r"\b(?:roles|positions|jobs|openings|careers|join)\b", re.I)
_ACCEPTED = {"accepted_and_mapped", "carried_forward"}


def _squash(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def parent_names(company: Company) -> list[str]:
    """Organisations accepted research names as this company's owner."""
    names: list[str] = []
    outcome = (company.research_outcomes or {}).get("parent_company")
    if isinstance(outcome, dict) and outcome.get("status") in _ACCEPTED:
        names.append(str(outcome.get("value") or ""))
        for item in company.research_evidence or []:
            if isinstance(item, dict) and item.get("field") == "parent_company":
                claim = item.get("claim")
                value = claim.get("parent_company") if isinstance(claim, dict) else claim
                names.append(value if isinstance(value, str) else "")
    # "CoreWeave, Inc. (NASDAQ: CRWV)" is CoreWeave.
    cleaned = [re.split(r"\s*[(,]", n)[0].strip() for n in names if n and n.strip()]
    return [n for n in dict.fromkeys(cleaned) if len(_squash(n)) >= 4]


def _company_terms(company: Company) -> list[re.Pattern[str]]:
    name = (company.name or "").strip()
    terms = {name, company.domain.split(".")[0]}
    words = name.split()
    if len(words) == 3 and words[1] in {"&", "and"}:
        terms.add(f"{words[0][0]}&{words[2][0]}")          # "Weights & Biases" -> "W&B"
    return [re.compile(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", re.I)
            for t in sorted(terms) if len(t) >= 3]


@dataclass
class ParentBoard:
    provider: str
    token: str
    owner: str
    via: str                    # the company's careers page that led there
    terms: list

    def names_company(self, posting: JobPosting) -> bool:
        text = f"{posting.title} {posting.department or ''}"
        return any(term.search(text) for term in self.terms)


def _owner_of(provider: str, token: str, parents: list[str]) -> Optional[str]:
    return next((p for p in parents if ats._board_token_related(provider, token, f"{_squash(p)}.com", p)), None)


async def find(fetcher: Any, company: Company, aliases: tuple[str, ...] = ()) -> Optional[ParentBoard]:
    parents = parent_names(company)
    get_page = getattr(fetcher, "get_page", None)
    if not parents or get_page is None:
        return None
    owned = (company.domain, *aliases)

    def own_host(url: str) -> bool:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        return any(host == d or host.endswith(f".{d}") for d in owned)

    site = (company.research_outcomes or {}).get("_site_profile") or {}
    pages = [company.careers_url, *(site.get("careers_pages") or []),
             *(f"https://{d}/careers" for d in owned)]
    pages = [u for u in dict.fromkeys(pages) if u and own_host(u)][:_MAX_CAREERS_PAGES]
    offsite_read = 0
    for page_url in pages:
        status, body, final_url = await get_page(page_url)
        if status != 200 or not body or not own_host(final_url):
            continue
        bodies = [body]
        for anchor in anchors(final_url, body):
            if offsite_read >= _MAX_OFFSITE_PAGES:
                break
            host = _squash((urlparse(anchor.url).hostname or "").removeprefix("www.").split(".")[0])
            if own_host(anchor.url) or host not in {_squash(p) for p in parents}:
                continue
            if not (is_listing_link(anchor) or _LINK_WORDS.search(f"{anchor.text} {urlparse(anchor.url).path}")):
                continue
            offsite_read += 1
            other_status, other_body, _ = await get_page(anchor.url)
            bodies.append(anchor.url)
            if other_status == 200:
                bodies.append(other_body)
        for text in bodies:
            for provider, token in ats.board_links(text):
                owner = _owner_of(provider, token, parents)
                if owner and await ats.ADAPTERS[provider].verify(fetcher, token):
                    return ParentBoard(provider, token, owner, final_url, _company_terms(company))
        # The owner's careers page often renders its board by script. Its own
        # name is then the one token worth asking for.
        if offsite_read:
            for parent in parents:
                for provider in ats.PROBEABLE_PROVIDERS:
                    token = _squash(parent)
                    if await ats.ADAPTERS[provider].verify(fetcher, token) \
                            and await ats.board_name_confirms(fetcher, provider, token, (f"{token}.com",), parent):
                        return ParentBoard(provider, token, parent, final_url, _company_terms(company))
    return None
