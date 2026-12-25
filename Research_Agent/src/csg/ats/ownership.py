"""Whether a job board whose address was only guessed is really this company's.

A guessed address proves nothing: "coherent" on one job system may be a
different Coherent, and a "macys" account on another names a different website.
A guessed board's openings count only when the board itself shows whose it is:

1. the website it declares is the company's; or
2. its openings give the company's web address; or
3. its page links to the company's website; or
4. the name it publishes is the company's -- for Greenhouse and Oracle, and
   elsewhere only when that name is more than one word. A corporate suffix
   ("Inc", "LLC") on either name is not part of the name: Rippling publishes
   "Bark Technologies, Inc" for Bark Technologies.

A board that declares somebody else's website is refused unless its openings
give the company's own address. A board linked from the company's site needs
none of this.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from ..http import safe_urlparse
from ..models import JobPosting

WEBSITE = "declared_website"
POSTINGS = "openings_give_company_address"
LINK = "board_links_company_website"
NAME = "published_name"
# The board's address was read from a source research or a search cited, and its own
# tenant (a Workday tenant, a UKG sub-domain) is this company's name. The address was
# not guessed, but the board does not otherwise declare whose it is.
CITED = "cited_address_names_company"

_BOARD_PAGES = {
    "lever": "https://jobs.lever.co/{}",
    "greenhouse": "https://job-boards.greenhouse.io/{}",
    "rippling": "https://ats.rippling.com/{}/jobs",
}


def _owned_host(url: str, owned: Iterable[str]) -> bool:
    host = (safe_urlparse(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith(f".{d}") for d in owned)


async def declared_website(fetcher: Any, provider: str, token: str) -> str:
    """The website the board says is the employer's, on the systems that say."""
    if provider == "ashby":
        status, body = await fetcher.get(f"https://jobs.ashbyhq.com/{token}")
        found = re.search(r'"publicWebsite"\s*:\s*"(https?:[^"]+)"', body or "") if status == 200 else None
        return found.group(1).replace("\\u002F", "/").replace("\\/", "/") if found else ""
    if provider == "workable":
        status, data = await fetcher.get_json(f"https://apply.workable.com/api/v1/accounts/{token}")
        return str(data.get("url") or "") if status == 200 and isinstance(data, dict) else ""
    return ""


def openings_give_address(postings: Iterable[JobPosting], owned: Iterable[str]) -> bool:
    """An opening gives the company's web address or an email address on it."""
    domains = "|".join(re.escape(d) for d in owned if "." in d)
    if not domains:
        return False
    address = re.compile(rf"(?<![a-z0-9-])(?:{domains})(?![a-z0-9-]|\.[a-z0-9])", re.I)
    return any(address.search(f"{p.description} {json.dumps(p.raw or {}, default=str)}") for p in postings)


async def _page_links_company(fetcher: Any, provider: str, token: str, owned: tuple[str, ...]) -> bool:
    template = _BOARD_PAGES.get(provider)
    if not template:
        return False
    status, body = await fetcher.get(template.format(token))
    if status != 200:
        return False
    return any(_owned_host(url, owned) for url in re.findall(r"href=[\"'](https?://[^\"']+)", body or ""))


async def _published_name(fetcher: Any, provider: str, token: str) -> str:
    if provider == "bamboohr":
        status, data = await fetcher.get_json(f"https://{token}.bamboohr.com/careers/company-info")
        result = data.get("result") if status == 200 and isinstance(data, dict) else None
        return str(result.get("name") or "") if isinstance(result, dict) else ""
    if provider == "workable":
        status, data = await fetcher.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{token}")
        return str(data.get("name") or "") if status == 200 and isinstance(data, dict) else ""
    if provider == "rippling":
        # The board page embeds its own record (``__NEXT_DATA__`` ``props.pageProps.apiData.jobBoard``) with the
        # ``companyName`` the customer set up; it publishes no website. Checked 2026-12-15 on live boards.
        from . import rippling
        status, body = await fetcher.get(_BOARD_PAGES["rippling"].format(token))
        return rippling.company_name(body) if status == 200 and body else ""
    return ""


# Corporate suffixes are not part of a name: "Bark Technologies, Inc" is Bark Technologies.
_SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "plc", "gmbh"}


def _name_words(value: Any) -> list[str]:
    words = re.findall(r"[a-z0-9]+", str(value or "").lower())
    while words and words[-1] in _SUFFIXES:
        words.pop()
    return words


async def proof(
    fetcher: Any, provider: str, token: str, owned: tuple[str, ...], names: Iterable[str],
    postings: Iterable[JobPosting],
) -> Optional[str]:
    """What shows the board is the company's, or None when nothing does."""
    from . import board_name_confirms

    website = await declared_website(fetcher, provider, token)
    if website and _owned_host(website, owned):
        return WEBSITE
    if openings_give_address(postings, owned):
        return POSTINGS
    if website:
        return None          # the board says it belongs to somebody else
    if await _page_links_company(fetcher, provider, token, owned):
        return LINK
    names = [n for n in names if n]
    if provider in ("greenhouse", "oracle"):
        for name in names:
            if await board_name_confirms(fetcher, provider, token, owned, name):
                return NAME
        return None
    # Anyone can open an account called by one common word.
    published = "".join(_name_words(await _published_name(fetcher, provider, token)))
    if published and any(len(_name_words(n)) > 1 and "".join(_name_words(n)) == published for n in names):
        return NAME
    return None
