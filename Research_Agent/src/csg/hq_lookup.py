"""The cheap question asked before research when a company's own site does not say where it is headquartered.

``hq_screen`` reads the site for nothing. What it cannot settle used to go on to paid research, which then found
some of those companies in other states (ten of forty in one Georgia run). Each is now looked up first:

1. one Serper search ($0.001), then one Exa search ($0.007) only when the first settles nothing; both only when
   ``search_provider`` may use them. The sentences they return are read by code, no model is involved;
2. for the companies neither could answer (no key, no credit, an outage), one Google question for each
   ``GOOGLE_BATCH`` of them.

A source counts only when it can be tied to this company and says where it is headquartered or located, today.
Sources are counted by publisher. The company's own statement decides; otherwise the publishers must agree, or one
side must have twice as many.

``settle`` makes the decision. A company enters research when something places it in the run and nothing better
places it elsewhere. One that nothing places anywhere is left out as unconfirmed: nothing is stored for it, so a
later run may find it again.

A company found by plain searches (``discovery/serper_search.py``) needs more, because the place beside its name is often
only where a job is: its own word or two publishers (``proof_needed``). What the search for its website already said is
judged first (``said_before``), so Exa is paid only when that is not enough.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Iterable, Optional

from . import geo_scope, hq_screen, search_provider
from .discovery.base import SERPER_SEARCH
from .geo_scope import Location, RunScope
from .hq_screen import INSIDE, OUTSIDE, UNKNOWN, Verdict
from .models import Company
from .urls import safe_urlparse as urlparse

STAGE = "hq_check"              # how these requests are named in the usage log
CONCURRENCY = 5
SECONDS_IN_ALL = 180.0          # a slow batch goes on with what was answered; the rest is unknown
GOOGLE_BATCH = 10
NOT_CONFIRMED = "headquarters not confirmed in the states this run covers"

OPEN = Verdict(UNKNOWN)

# (domain, name) of each company -> {domain: (headquarters as stated, where it was read)}; see WebSearchProvider.locate
AskGoogle = Callable[[list[Any]], Awaitable[dict[str, tuple[str, Optional[str]]]]]


# --- places in a sentence -----------------------------------------------------------------

_MORE_COUNTRIES = ("Taiwan", "Bangladesh", "Sri Lanka", "Cyprus", "Luxembourg", "Malta", "Croatia", "Slovakia",
                   "Slovenia", "Iceland", "Armenia", "Belarus", "Russia", "Qatar", "Ecuador", "Bolivia", "Paraguay",
                   "Guatemala", "Honduras", "El Salvador", "Dominican Republic", "Morocco", "Tunisia", "Ghana",
                   "Nepal", "Kazakhstan", "The Netherlands", "U.K.", "UAE", "UK")


def _country_names() -> list[str]:
    from .discovery.site_extractors import _COUNTRIES

    foreign = [c.title() for c in _COUNTRIES if geo_scope.is_us_country(c) is False and c != "uk"]
    return sorted({*foreign, *_MORE_COUNTRIES}, key=len, reverse=True)


_FOREIGN = "|".join(re.escape(c) for c in _country_names())
_STATE_NAMES = "|".join(sorted(map(re.escape, geo_scope.US_STATES.values()), key=len, reverse=True))
_AFTER_COMMA = re.compile(rf",\s*(?:(?P<country>{_FOREIGN})|(?P<state>{hq_screen._STATE}))(?![\w])")
# A state or country standing alone: "headquartered in Maryland", "in New York City". Not "Kansas City".
_ALONE = re.compile(rf"(?:(?P<country>{_FOREIGN})|(?P<state>New York City|(?:{_STATE_NAMES})(?!\s+[A-Z])))(?![\w,])")
# What follows is about something other than the headquarters.
_CUT = re.compile(r"\s+(?:with|while|where|serving|plus|as well as|and\s+(?:has|have|had|also|operates|employs|serves"
                  r"|maintains|was|is|offices))\b|[;|·•()…]|\.\.\.|\s[-–—]\s", re.I)
_LONGEST = 140
# What may stand before the state: a street, a city. "Atlanta, we work across the USA, Canada" is not in Canada.
_UP_TO_STATE = re.compile(r"(?:(?:[A-Z0-9#&][\w.'’#&/\-]*|of|de|del|la|the|downtown|suburban|metro|and|or|[,.])\s*)*")


def places(text: str) -> list[Location]:
    """The states or countries a phrase such as "Boulder, Colorado, United States, with an office in Austin" gives
    for its first place. A city alone says nothing."""
    text = _CUT.split(text.lstrip(" :,-–—|)]\t"))[0][:_LONGEST]
    found: list[tuple[int, Location]] = []
    for hit in _AFTER_COMMA.finditer(text):
        if not _UP_TO_STATE.fullmatch(text[:hit.start()]):
            break
        here = Location("elsewhere") if hit["country"] else Location("state", geo_scope.normalize_state(hit["state"]))
        # "Toronto, ON, Canada", "Perth, WA, Australia": the country is the last word on the same place.
        if here.kind == "elsewhere" and found and found[-1][0] == hit.start():
            found.pop()
        found.append((hit.end(), here))
    if not found:
        found = [(0, Location("state", geo_scope.normalize_state(hit["state"])))
                 for hit in hq_screen._POSTAL.finditer(text)]
    if not found and (hit := _ALONE.match(text)):
        found = [(0, Location("elsewhere") if hit["country"] else
                  Location("state", geo_scope.normalize_state(hit["state"].removesuffix(" City"))))]
    return [where for _, where in found if where.kind == "elsewhere" or where.state]


# --- whether a source is about this company -------------------------------------------------

# Company profiles: the first place such a page gives is where the company is.
_PROFILES = re.compile(
    r"(?:^|\.)(?:linkedin\.com/(?:company|school)|crunchbase\.com/organization|cbinsights\.com/company"
    r"|zoominfo\.com/c|pitchbook\.com/profiles/company|bloomberg\.com/profile/company|owler\.com/company"
    r"|rocketreach\.co|leadiq\.com/c|growjo\.com/company|craft\.co|datanyze\.com/companies|apollo\.io/companies)/"
    r"(?P<slug>[^/?#]+)", re.I)
_SUFFIX = re.compile(r"(?:incorporated|inc|llc|ltd|corporation|corp|company|profile\w*)$")


def _letters(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").casefold())


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _publisher(url: str) -> str:
    return ".".join(_host(url).split(".")[-2:])


@dataclass(frozen=True)
class _Who:
    domain: str
    names: tuple[str, ...]      # as sentences spell it
    full: str                   # letters of a name of two words or more, else ""

    @classmethod
    def of(cls, candidate: Any) -> "_Who":
        from .claim_matching import company_names

        domain = str(candidate.domain).lower().removeprefix("www.")
        names = company_names(getattr(candidate, "name", None), domain)
        several = [n for n in names if len(n.split()) > 1]
        return cls(domain, names, _SUFFIX.sub("", _letters(several[-1])) if several else "")

    def named_in(self, text: str) -> bool:
        from .claim_matching import Subject

        return Subject(names=self.names, domain=self.domain).named_in(text)

    def owns(self, url: str) -> bool:
        host = _host(url)
        return host == self.domain or host.endswith("." + self.domain)

    def profile(self, url: str) -> bool:
        """A directory's page whose address is this company's: its web name, or its full name of several words."""
        hit = _PROFILES.search(_host(url) + (urlparse(url).path or ""))
        if not hit:
            return False
        slug = _letters(hit["slug"])
        short, stem = _SUFFIX.sub("", slug), _letters(self.domain.split(".")[0])
        return stem in (slug, short) or bool(self.full) and slug.startswith(self.full)

    def is_about(self, result: Any) -> bool:
        """One word ("Summit", "Beacon") names many companies: then the page must show this one's web address."""
        if self.owns(result.url) or self.profile(result.url) or self.domain in f"{result.title} {result.text}".lower():
            return True
        return bool(self.full) and self.full in _letters(f"{result.title} {result.text}")


# --- what a source says ---------------------------------------------------------------------

_HEADQUARTERS = re.compile(
    r"\b(?:headquartered|headquarters?|head\s+office|HQ)\b(?:\W+(?:is|are|location|address|located|based|currently|now"
    r"|proudly|in|at|the|city|of)\b)*", re.I)
_LOCATED = re.compile(r"\b(?:is|are)\s+(?:located|based)\s+(?:in|at)\b|\bbased\s+in\b", re.I)
_BASED = re.compile(rf"(?P<place>[A-Z][\w.'’ ]{{1,40}},\s*(?:{hq_screen._STATE}|{_FOREIGN}))-based\b")
# What may stand before "headquarters" when the company is not named again.
_SELF = re.compile(r"^\W*(?:(?:the|our|its|their|global|corporate|company|company's|world|main|we|we're|it|is|are|firm"
                   r"|organization|startup|proudly|currently|now|address|location)\b\W*)*$", re.I)
_PLACE_LINE = re.compile(rf"[A-Z][\w.'’\- ]{{1,40}},\s*(?:{hq_screen._STATE}|{_FOREIGN})(?:,?\s*\d{{5}}(?:-\d{{4}})?)?"
                         r"(?:,\s*(?:United States(?: of America)?|USA?|U\.S\.A?\.?))?\.?")
_LABEL = re.compile(r"\W*(?:(?:company|corporate|global)\s+)?(?:headquarters?|head\s+office|HQ)(?:\s+location)?\W*", re.I)


@dataclass(frozen=True)
class Said:
    where: Location
    publisher: str
    url: str
    excerpt: str
    own: bool = False       # the company's own page names its headquarters


def _lines(result: Any) -> list[str]:
    page = search_provider.document(result)
    out, blocks = [], page.blocks
    for index, block in enumerate(blocks):
        if _LABEL.fullmatch(block) and index + 1 < len(blocks):
            out.append(f"Headquarters: {blocks[index + 1]}")
        elif len(block) <= 200 and _LABEL.match(block):
            out.append(block)       # whole: "Headquarters 12 Oak Rd, Ste. 800 Cincinnati, OH 45209" is one address
    return [*out, *search_provider._sentences(page)]


def read(results: Iterable[Any], candidate: Any) -> list[Said]:
    """What the returned pages say about where this company is, one statement for each publisher and page."""
    who = _Who.of(candidate)
    said: list[Said] = []
    for result in results:
        if not who.is_about(result):
            continue
        own = who.owns(result.url)
        directory = bool(_PROFILES.search(_host(result.url) + (urlparse(result.url).path or "")))
        for line in _lines(result):
            if len(line) > 600 or hq_screen._ONE_OF_SEVERAL.search(line) or hq_screen._NOT_TODAY.search(line):
                continue
            where: list[Location] = []
            strong = _HEADQUARTERS.search(line)
            for hit in (*_HEADQUARTERS.finditer(line), *_LOCATED.finditer(line)):
                if not where and (who.named_in(line[:hit.start()]) or _SELF.match(line[:hit.start()])):
                    where = places(line[hit.end():])
            if not where and (hit := _BASED.search(line)) and who.named_in(line[hit.end():hit.end() + 80]):
                where = places(hit["place"])
            if not where and directory and (_PLACE_LINE.fullmatch(line)
                                            or len(line) <= 160 and hq_screen._POSTAL.search(line)):
                where = places(line)
            if where:
                said += [Said(w, _publisher(result.url), result.url, " ".join(line.split())[:300], own and bool(strong))
                         for w in where]
                break
    return said


def judge(said: list[Said], scope: RunScope) -> tuple[Verdict, int]:
    """(what the sources establish, how many publishers say so)."""
    def verdict(items: list[Said], place: str) -> Verdict:
        reason = "" if place == INSIDE else geo_scope.describe_outside(scope, items[0].where) or ""
        return Verdict(place, reason, items[0].url, items[0].excerpt, "search_sources")

    for group in ([s for s in said if s.own], said):
        inside = [s for s in group if scope.covers(s.where)]
        # A publisher that names a place in the run and another one is not evidence for elsewhere.
        named = {s.publisher for s in inside}
        outside = [s for s in group if scope.is_outside(s.where) and s.publisher not in named]
        yes, no = len(named), len({s.publisher for s in outside})
        if yes and yes >= 2 * no:
            return verdict(inside, INSIDE), yes
        if no and no >= 2 * yes:
            return verdict(outside, OUTSIDE), no
    return Verdict(UNKNOWN), 0


# --- asking ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Looked:
    verdict: Verdict = Verdict(UNKNOWN)
    publishers: int = 0
    answered: bool = False      # some provider answered, whether or not that settled it


def _providers() -> tuple[str, ...]:
    """Cheapest first, and only those research itself may use (a key and the recorded permission)."""
    chosen, _why = search_provider.choice()
    uses = search_provider._USES.get(chosen or "", ())
    return tuple(p for p in (search_provider.SERPER, search_provider.EXA) if p in uses)


def _queries(company: Company, providers: tuple[str, ...]) -> list[Any]:
    def text(provider: str, words: str) -> Any:
        return search_provider.Query.of(provider, f"{search_provider._who(company, company.name or '', provider)} {words}")

    asked = [text(p, "headquarters" if p == search_provider.SERPER else "company headquarters location")
             for p in providers]
    return asked if providers != (search_provider.SERPER,) else [*asked, text(providers[0], "office address city state")]


def proof_needed(candidate: Any) -> bool:
    """Whether one publisher, or the place beside its name in a search result, is not enough to place this company."""
    return getattr(candidate, "source", None) == SERPER_SEARCH


def _settled(candidate: Any, said: list[Said], scope: RunScope) -> tuple[Verdict, int, bool]:
    """(what the sources say, how many publishers say so, whether that settles it for this company)."""
    verdict, count = judge(said, scope)
    enough = verdict.place == OUTSIDE or count > 1 or any(s.own and scope.covers(s.where) for s in said)
    return verdict, count, verdict.place != UNKNOWN and (enough or not proof_needed(candidate))


async def look_up(candidates: list[Any], scope: RunScope, *, run_id: Optional[str] = None,
                  ask_google: Optional[AskGoogle] = None, client: Any = None,
                  said_before: Optional[dict[str, list[Said]]] = None) -> dict[str, Looked]:
    """domain -> what was found. Never raises; a company nothing answered for is unknown. ``said_before`` holds what
    the search for a company's website already returned about where it is: that search is not made again."""
    said_before = said_before or {}
    found: dict[str, Looked] = {c.domain: Looked() for c in candidates}
    for candidate in candidates:
        if said_before.get(candidate.domain):
            verdict, count, settled = _settled(candidate, said_before[candidate.domain], scope)
            found[candidate.domain] = Looked(verdict if settled else Verdict(UNKNOWN), count, settled)
    everyone, candidates = candidates, [c for c in candidates if not found[c.domain].answered]
    providers = _providers()
    if providers and candidates:
        gate, refused = asyncio.Semaphore(CONCURRENCY), set()

        async def one(candidate: Any, shared: Any) -> None:
            company = Company(domain=candidate.domain, name=candidate.name)
            said = list(said_before.get(candidate.domain) or ())
            asked = _queries(company, providers)
            if candidate.domain in said_before and asked[0].provider == search_provider.SERPER:
                asked = asked[1:]
            async with gate:
                for query in asked:
                    if query.provider in refused:      # a refused key is not tried once for every company
                        continue
                    got = await search_provider.find(company, query.provider, [query], run_id=run_id, client=shared,
                                                     stage=STAGE)
                    if got.refused:
                        refused.add(query.provider)
                    if got.failed or not got.queries:
                        continue
                    said += read(got.results, candidate)
                    verdict, count, settled = _settled(candidate, said, scope)
                    found[candidate.domain] = Looked(verdict if settled else Verdict(UNKNOWN), count, True)
                    if settled:
                        return

        shared = client or search_provider.new_client()
        tasks = [asyncio.ensure_future(one(c, shared)) for c in candidates]
        try:
            await asyncio.wait(tasks, timeout=SECONDS_IN_ALL)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if client is None:
                await shared.aclose()
    left = [c for c in everyone if not found[c.domain].answered]
    for start in range(0, len(left) if ask_google else 0, GOOGLE_BATCH):
        batch = left[start:start + GOOGLE_BATCH]
        try:
            answers = await ask_google(batch)
        except Exception as exc:
            print(f"  [WARN] headquarters check failed: {type(exc).__name__}")
            break
        for candidate in batch:
            if candidate.domain not in answers:
                continue
            stated, url = answers[candidate.domain]
            where = places(f"{stated}") or [hq_screen.read_place(stated)]
            said = [Said(w, _publisher(url or ""), url or "", stated[:300]) for w in where if w.kind != "unlocated"]
            said += said_before.get(candidate.domain) or ()
            verdict, count, settled = _settled(candidate, said, scope)
            found[candidate.domain] = Looked(
                replace(verdict, url=url or None) if settled else Verdict(UNKNOWN), count, True)
    return found


# --- the decision ---------------------------------------------------------------------------

def settle(candidate: Any, site: Optional[Verdict], looked: Optional[Looked], scope: RunScope) -> Optional[Verdict]:
    """Why this company is left out of the run, or None: it is researched."""
    site, looked = site or Verdict(UNKNOWN), looked or Looked()
    for verdict in (site, looked.verdict):
        if verdict.place == INSIDE:
            return None
        if verdict.place == OUTSIDE:
            # One publisher's word does not outweigh an address in the run on the company's own site.
            if verdict is looked.verdict and looked.publishers < 2 and site.printed == INSIDE:
                break
            return verdict
    claim = hq_screen.read_place(hq_screen.claimed(candidate, scope))
    if scope.is_outside(claim) or site.printed == OUTSIDE:
        return Verdict(OUTSIDE, NOT_CONFIRMED, basis="unconfirmed")
    if (scope.covers(claim) and not proof_needed(candidate)) or site.printed == INSIDE:
        return None
    return Verdict(OUTSIDE, NOT_CONFIRMED, basis="unconfirmed")
