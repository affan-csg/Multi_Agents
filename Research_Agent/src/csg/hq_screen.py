"""Where a discovered company is headquartered, asked before anything is paid for it.

Discovery is asked for companies headquartered in the run's region and answers with some that only have an
office there. The search model's own word is not proof either way, so the company's own site is read first: its
home page and up to ``MAX_PAGES`` of its about, contact and legal pages, over the same safe, robots-respecting
reader research uses. No model and no search is involved.

* ``inside``   the site says its headquarters is in a state the run covers;
* ``outside``  the site itself says it is headquartered somewhere else. Only this leaves a company out;
* ``unknown``  the site does not say, cannot be read, or contradicts itself. It is then looked up for about a
               tenth of a cent before anything else is paid for it (``hq_lookup``).

What counts as saying so is strict in one direction only. "Outside" needs a sentence or a labelled address naming
the headquarters (never an office, a regional headquarters, a former one, or a page the reader could not open),
or a weaker statement (a postal address, an address in the page's structured data, a city with no state) that
agrees with the headquarters the search named independently, on a site that shows no address inside the region.
A headquarters stated inside the region keeps the company whatever else is said.

``rank`` orders what is left, so the companies most likely to be in the region are looked up and researched first
and one the search itself places elsewhere last.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import asdict, dataclass
from typing import Any, Optional

from . import geo_scope
from .geo_scope import Location, RunScope
from .urls import safe_urlparse as urlparse

INSIDE = "inside"
OUTSIDE = "outside"
UNKNOWN = "unknown"

SWITCH = "RESEARCH_DISCOVERY_CHECK_HQ"
MAX_PAGES = 4                 # beyond the home page
SECONDS_PER_COMPANY = 45.0
SECONDS_IN_ALL = 240.0        # a slow batch goes on with what was read; the rest is unknown
CONCURRENCY = 8

_PAGE_KINDS = ("contact", "about", "legal")
# "East Coast headquarters", "US headquarters": one office of several, never where the company is not.
_ONE_OF_SEVERAL = re.compile(
    r"\b(?:regional|coast|north\s+america\w*|americas?|u\.?s\.?a?|united\s+states|canad\w+|uk|european?|emea|apac|asia\w*"
    r"|latam|midwest\w*|(?:north|south)?(?:east|west)(?:ern)?|northern|southern|division\w*|second|dual|co)[\s-]+"
    r"(?:\w+\s+){0,1}(?:headquarter\w*|hq|head\s+office)\b", re.I)
_SHARED = re.compile(r"\b(?:second|dual|co)[\s-]", re.I)      # a second headquarters is one; a regional one is an office
_NOT_TODAY = re.compile(
    r"\b(?:former(?:ly)?|previous(?:ly)?|originally|once|used\s+to|relocat\w*|mov(?:ed|es|ing)|will\s+be|until|new\s+headquarters)\b",
    re.I)


@dataclass(frozen=True)
class Verdict:
    place: str                       # INSIDE | OUTSIDE | UNKNOWN
    reason: str = ""                 # why it is outside, in the words every list uses
    url: Optional[str] = None
    excerpt: Optional[str] = None
    basis: str = ""                  # "own_site" | "own_site_and_search" | "stored_research" | "search_sources" | "unconfirmed"
    printed: str = ""                # UNKNOWN only: whether every address the site shows is INSIDE or OUTSIDE the run

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v}


_UNKNOWN = Verdict(UNKNOWN)


def enabled() -> bool:
    """RESEARCH_DISCOVERY_CHECK_HQ (default on): off keeps every company for research to place."""
    return os.environ.get(SWITCH, "true").strip().lower() not in ("0", "false", "no", "off")


# --- places -------------------------------------------------------------------------------

def _foreign(name: str) -> bool:
    from .discovery.site_extractors import _COUNTRIES

    key = re.sub(r"\s+", " ", name.casefold().replace(".", "")).strip()
    return key in _COUNTRIES and geo_scope.is_us_country(key) is False


def read_place(text: Any) -> Location:
    """"Orlando, FL", "Greenwich, Connecticut, USA" or "Netanya, Israel". A city alone says nothing."""
    parts = [p.strip() for p in str(text or "").split(",") if p.strip()]
    if len(parts) > 1 and _foreign(parts[-1]):
        return Location("elsewhere")
    if len(parts) == 1 and _foreign(parts[0]):
        return Location("elsewhere")
    state = geo_scope.normalize_state(text)
    return Location("state", state) if state else Location("unlocated")


def claimed(candidate: Any, scope: RunScope) -> Optional[str]:
    """The headquarters the search named. ``location`` is the region that was searched, so it counts only when
    it says something else."""
    stated = getattr(candidate, "headquarters", None)
    if stated:
        return str(stated)
    location = getattr(candidate, "location", None)
    return str(location) if location and geo_scope.region_key(location) != scope.key else None


def _city(text: Any) -> str:
    from .discovery.site_profile import _city_key

    return _city_key(str(text or "").split(",")[0])


# --- the company's own pages ----------------------------------------------------------------

@dataclass(frozen=True)
class _Said:
    where: Location
    city: str
    strong: bool        # names THE headquarters, today
    url: str
    excerpt: str
    address: bool = False   # only an address, or a regional headquarters: any office has one


_STATE = "|".join(re.escape(s) for s in sorted((*geo_scope.US_STATES, *geo_scope.US_STATES.values(), "D.C."),
                                               key=len, reverse=True))
# "Cincinnati, OH 45209", "Park City Utah, 84060", "Cupertino, CA, US 95014"
_POSTAL = re.compile(rf"(?P<before>[^\n|]{{0,60}}?)[\s,]+(?P<state>{_STATE})[\s,]+(?:US(?:A)?[\s,]+)?\d{{5}}(?:-\d{{4}})?\b")
_PLACE_LINE = re.compile(rf"^[A-Z][A-Za-z.'’\- ]{{2,40}},\s*(?P<state>{_STATE})(?:,?\s*(?:US|USA|United States))?$")


def _addresses(page: Any, claim: Optional[str]) -> list[_Said]:
    """Postal addresses the page prints, and the place the search named when the page prints it as an address."""
    from .discovery import site_extractors

    blocks = [b.text for b in site_extractors.text_blocks(page.body, read_anyway=frozenset({"footer", "aside"}))]
    city, searched = _city(claim), read_place(claim)
    said: list[_Said] = []
    for index, text in enumerate(blocks):
        line = _PLACE_LINE.match(text)
        if line:
            said.append(_Said(read_place(text), _city(text), False, page.url, text, True))
        if len(text) > 80 and not _POSTAL.search(text):
            continue
        # An address is often laid out one line per block: "Fairlawn," / "OH 44333".
        together = text if _POSTAL.search(text) else " ".join(blocks[index:index + 3])[:200]
        for found in _POSTAL.finditer(together):
            before = _key(found.group("before"))
            said.append(_Said(read_place(found.group("state")), city if city and before.endswith(city) else "",
                              False, page.url, " ".join(found.group(0).split())[:300], True))
        if searched.kind == "elsewhere" and city and len(text) <= 160 and re.search(r"\d", text) \
                and re.search(rf"\b{re.escape(city)}\b", _key(text)):
            said.append(_Said(searched, city, False, page.url, text, True))
    return said


def _key(text: str) -> str:
    from .discovery.site_profile import _city_key

    return _city_key(text)


def _statements(page: Any, names: tuple[str, ...], claim: Optional[str]) -> list[_Said]:
    from .discovery import site_extractors, site_profile

    said: list[_Said] = []

    def add(city: str, region: str, excerpt: str, strong: bool) -> None:
        where = read_place(f"{city}, {region}") if region else Location("unlocated")
        several = _ONE_OF_SEVERAL.search(excerpt)
        strong = strong and not several and not _NOT_TODAY.search(excerpt)
        # "Southeast headquarters: Atlanta" is an office there: it neither confirms nor excludes on its own.
        said.append(_Said(where, _city(city), strong, page.url, " ".join(excerpt.split())[:300],
                          address=bool(several) and not _SHARED.search(several.group(0))))

    for st in site_extractors.hq_statements(page.body, names):
        add(st.city, st.state, st.excerpt, True)
    labelled = site_extractors.headquarters_statement(page.body, names)
    if labelled:
        place, excerpt = labelled
        add(place.get("city", ""), place.get("country") if _foreign(place.get("country") or "")
            else place.get("state") or "", excerpt, True)
    for st in site_profile._markup_places(page):
        add(st.city, st.state, st.excerpt, False)
    return said + _addresses(page, claim)


def judge(said: list[_Said], scope: RunScope, claim: Optional[str]) -> Verdict:
    """What the statements read so far establish."""
    for one in said:
        if scope.covers(one.where) and not one.address:
            return Verdict(INSIDE, url=one.url, excerpt=one.excerpt, basis="own_site")
    searched = read_place(claim)
    for one in said:
        if one.strong and scope.is_outside(one.where):
            return Verdict(OUTSIDE, geo_scope.describe_outside(scope, one.where) or "", one.url, one.excerpt, "own_site")
    if scope.is_outside(searched) and not any(scope.covers(one.where) for one in said):
        for one in said:
            same_state = one.where.kind == searched.kind and one.where.state == searched.state
            same_city = bool(one.city) and one.city == _city(claim)
            # An address must be the search's own city. A headquarters named by its city alone takes the
            # state from the search.
            if (same_state and (same_city or not one.address)) or (
                    same_city and one.strong and one.where.kind == "unlocated"):
                return Verdict(OUTSIDE, geo_scope.describe_outside(scope, searched) or "", one.url, one.excerpt,
                               "own_site_and_search")
    shown = {INSIDE if scope.covers(one.where) else OUTSIDE for one in said if one.where.kind != "unlocated"}
    return Verdict(UNKNOWN, printed=shown.pop()) if len(shown) == 1 else _UNKNOWN


async def _check(fetcher: Any, candidate: Any, scope: RunScope) -> Verdict:
    from .discovery import site_profile as sp

    domain = sp.normalize_domain(candidate.domain)
    home, _robots, _attempts, rules = await sp._resolve_site(fetcher, domain)
    if home is None:
        return _UNKNOWN
    names = tuple(n for n in (candidate.name or "", domain.split(".")[0]) if len(n) >= 3)
    claim = claimed(candidate, scope)
    said = _statements(home, names, claim)
    listed = sp._prioritized_pages(home, sp._pick_links(home.body, home.url, domain), [], domain)
    queue = [url for kind in _PAGE_KINDS for k, url in listed if k == kind]
    # Every page is read before "outside" is concluded: one that names an in-region headquarters wins.
    read = {urlparse(home.url).path.rstrip("/")}
    for url in queue:
        if len(read) > MAX_PAGES or judge(said, scope, claim).place == INSIDE:
            break
        path = urlparse(url).path or "/"
        if path.rstrip("/") in read or not sp._robots_allows(rules, path):
            continue
        read.add(path.rstrip("/"))
        page = await fetcher.fetch(url, domain=domain)
        if page.status == 200 and page.body and not sp._challenge_marker(page):
            said += _statements(page, names, claim)
    return judge(said, scope, claim)


async def screen(candidates: list[Any], scope: RunScope, fetcher: Any = None) -> dict[str, Verdict]:
    """domain -> verdict. Never raises; a company that could not be checked in time is unknown."""
    if not candidates or not scope.states or not enabled():
        return {}
    own = fetcher is None
    found: dict[str, Verdict] = {}
    try:
        if own:
            from .discovery import site_profile

            fetcher = site_profile.SafeSiteFetcher(max_concurrency=CONCURRENCY)
        gate = asyncio.Semaphore(CONCURRENCY)

        async def one(candidate: Any) -> None:
            async with gate:
                try:
                    found[candidate.domain] = await asyncio.wait_for(
                        _check(fetcher, candidate, scope), SECONDS_PER_COMPANY)
                except Exception:
                    found[candidate.domain] = _UNKNOWN

        tasks = [asyncio.ensure_future(one(c)) for c in candidates]
        try:
            await asyncio.wait(tasks, timeout=SECONDS_IN_ALL)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return found
    except Exception:
        return found
    finally:
        if own and fetcher is not None:
            try:
                await fetcher.__aexit__(None, None, None)
            except Exception:
                pass


# --- the order of research --------------------------------------------------------------------

CONFIRMED, LIKELY, OPEN, DOUBTFUL = range(4)


def rank(candidate: Any, verdict: Optional[Verdict], scope: RunScope) -> int:
    """Confirmed in the region, then named there by the search, then nothing known, then named elsewhere by the
    search but not confirmed (``DOUBTFUL``)."""
    if verdict is not None and verdict.place == INSIDE:
        return CONFIRMED
    if not scope.states:
        return OPEN
    where = read_place(claimed(candidate, scope))
    return LIKELY if scope.covers(where) else DOUBTFUL if scope.is_outside(where) else OPEN
