"""Where a stored company is, and which states a discovery run covers.

Discovery asks Gemini for companies "in a region", so a region or a city hub says
where the search looked, never where a company is headquartered ("Augusta" is in
Georgia and in Maine; "Columbus" in Ohio and in Georgia). The only evidence of a
company's state is what research accepted for its headquarters, so that is what
this module reads:

  * ``state``      -- a US state (or DC) the stored headquarters names;
  * ``elsewhere``  -- a headquarters research placed outside the United States;
  * ``unlocated``  -- no usable state. The stored discovery region is kept beside
                      it, but only as "which search surfaced this", never as a
                      location.

Pure functions; nothing here reads or writes the database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

US_STATES: dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}

_SPACES = re.compile(r"\s+")
_ZIP_TAIL = re.compile(r"\s+\d{5}(?:-\d{4})?$")


def _clean(text: str) -> str:
    """Lower-case, periods dropped ("D.C." -> "dc"), spaces collapsed."""
    return _SPACES.sub(" ", text.casefold().replace(".", "")).strip()


_BY_NAME: dict[str, str] = {_clean(name): code for code, name in US_STATES.items()}
_BY_NAME.update({"washington dc": "DC", "washington d c": "DC", "dc": "DC"})
_BY_CODE = frozenset(US_STATES)
_COUNTRY_WORDS = frozenset({"us", "usa", "united states", "united states of america", "america"})


def normalize_state(raw: Any) -> Optional[str]:
    """The two-letter code for a US state (or DC) named by free text, else None.

    Accepts a code ("GA", "ga."), a name ("Georgia"), or a place string whose
    last meaningful part is one ("Atlanta, GA", "Georgia, USA", "Atlanta, GA
    30303"). Non-US places and anything unrecognised give None; nothing is guessed
    from a city.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    for part in reversed([p.strip() for p in text.split(",") if p.strip()]):
        key = _clean(_ZIP_TAIL.sub("", part))
        if key.startswith("state of "):
            key = key[len("state of "):]
        if not key or key in _COUNTRY_WORDS:
            continue
        code = key.upper()
        if len(key) == 2 and code in _BY_CODE:
            return code
        return _BY_NAME.get(key)
    return None


def is_us_country(raw: Any) -> Optional[bool]:
    """True/False for a stated country, None when none is stated."""
    key = _clean(str(raw)) if raw is not None else ""
    if not key:
        return None
    return key in _COUNTRY_WORDS


def same_place(a: Any, b: Any) -> bool:
    """Two stored headquarters that name one place in different words: "Atlanta, GA, US" and "Atlanta, Georgia,
    United States". The city must be the same; a state or country only one of them gives is no disagreement."""
    if not (isinstance(a, dict) and isinstance(b, dict)):
        return False
    city = [_clean(str(v.get("city") or "")) for v in (a, b)]
    if not city[0] or city[0] != city[1]:
        return False
    states = [v.get("state") for v in (a, b)]
    if all(states):
        known = [normalize_state(s) for s in states]
        if not (known[0] == known[1] if all(known) else _clean(str(states[0])) == _clean(str(states[1]))):
            return False
    countries = [v.get("country") for v in (a, b)]
    if all(countries):
        us = [is_us_country(c) for c in countries]
        return us[0] == us[1] and (bool(us[0]) or _clean(str(countries[0])) == _clean(str(countries[1])))
    return True


def region_key(raw: Any) -> str:
    """The comparison key for a discovery region name ("" when there is none)."""
    return _clean(str(raw)) if raw else ""


@dataclass(frozen=True)
class Location:
    """What a stored company row says about where the company is."""
    kind: str                    # "state" | "elsewhere" | "unlocated"
    state: Optional[str] = None  # set only when kind == "state"
    region: str = ""             # the stored discovery region key; not a location
    found_in: str = field(default="", compare=False)   # that region's own name, to look up its states


def row_location(row: dict[str, Any], resolve: Optional[Callable[[Optional[str]], str]] = None) -> Location:
    """Read a `companies` row's location from its accepted headquarters.

    `hq_state` is copied from the accepted headquarters value, so it is read
    first; the headquarters envelope is the fallback for rows written before that
    copy existed. A stated non-US country wins over any state text.

    `resolve` names the stored discovery region the way the run names its own
    ("west coast", "West  Coast" and "West Coast" are one region). A row with no
    region keeps "": nothing is claimed about which search surfaced it.
    """
    raw_region = row.get("region")
    found_in = str((resolve(raw_region) if resolve and raw_region else raw_region) or "")
    region = region_key(found_in)
    envelope = row.get("headquarters")
    value = envelope.get("value") if isinstance(envelope, dict) else None
    hq = value if isinstance(value, dict) else {}
    if is_us_country(hq.get("country")) is False:
        return Location("elsewhere", None, region, found_in)
    state = normalize_state(row.get("hq_state")) or normalize_state(hq.get("state"))
    if state:
        return Location("state", state, region, found_in)
    return Location("unlocated", None, region, found_in)


@dataclass(frozen=True)
class RunScope:
    """The states one discovery run covers, and the key of its search region."""
    region: str                  # canonical region name, as stored on companies
    key: str                     # comparison key of `region`
    states: frozenset[str]
    # Names a stored region the way this run names its own; None compares keys as stored.
    resolve: Optional[Callable[[Optional[str]], str]] = field(default=None, compare=False, repr=False)
    # The states another region covers, by its name (empty when it has none, or nothing is known of it).
    states_of: Optional[Callable[[str], frozenset[str]]] = field(default=None, compare=False, repr=False)

    def covers(self, location: Location) -> bool:
        """A company whose stored state is one this run covers."""
        return location.kind == "state" and location.state in self.states

    def found_away_from_home(self, location: Location) -> bool:
        """The region that found this company does not cover the state it is headquartered in, so no run that
        does cover it has considered the company yet. A company with no stored region, or one whose region's
        states are not known, says nothing."""
        if location.kind != "state" or not location.found_in or self.states_of is None:
            return False
        theirs = self.states_of(location.found_in)
        return bool(theirs) and location.state not in theirs

    def already_researched(self, location: Location) -> bool:
        """A company in this run's states that a run covering its state has already researched."""
        return self.covers(location) and not self.found_away_from_home(location)

    def is_outside(self, location: Location) -> bool:
        """A stored headquarters outside every state this run covers. An unlocated company never is, and a run
        that covers no states has no outside."""
        return bool(self.states) and (location.kind == "elsewhere"
                                      or (location.kind == "state" and location.state not in self.states))

    def same_region(self, location: Location) -> bool:
        """A company this run's own region already surfaced, wherever its headquarters is.

        Region here is the search the company was found by (``companies.region``), never
        a location: a company found under this region is researched once for it, even
        when its accepted headquarters turns out to be in another state or country.
        A company with no stored region says nothing, so nothing is claimed."""
        return bool(self.key) and bool(location.region) and location.region == self.key

    def same_search(self, location: Location) -> bool:
        """An unlocated company that this same search region already surfaced.

        This claims nothing about where the company is, only that an identical
        search has already been through it."""
        return location.kind == "unlocated" and bool(self.key) and location.region == self.key


# Where a run records that a company it researched is outside the states it covers,
# per run id, in the company's research_outcomes. Nothing is written for any other company.
OUTSIDE_KEY = "_geography"


def outside_reason(scope: RunScope, row: dict[str, Any]) -> Optional[str]:
    """Why research places this company outside the run, or None.

    Only an accepted headquarters says so. A company with no usable state stays
    eligible (nothing is claimed about where it is), and a run that covers no
    states excludes nothing."""
    return describe_outside(scope, row_location(row, scope.resolve))


def describe_outside(scope: RunScope, where: Location) -> Optional[str]:
    """The one wording for a headquarters outside the run, wherever it was read; None when it is not."""
    if not scope.is_outside(where):
        return None
    if where.kind == "elsewhere":
        return "headquartered outside the United States"
    return f"headquartered in {US_STATES[where.state]}, outside the states this run covers"


def record(scope: RunScope, company: Any, run_id: str) -> Optional[str]:
    """Write on the company what its accepted headquarters says about this run, and return the reason it is
    outside (None when it is not). The one place the mark is made, for every path that saves a run's research.

    A company this run marked earlier whose headquarters is now accepted inside the run (or no longer says) has
    its mark lifted, kept as an explicit None. Nothing is written for any other company, and a run whose states
    are unknown changes nothing.

    A company another region found, headquartered outside that region, belongs to the first run that covers its
    state: its region becomes this one, so this region does not research it a second time. Its earlier marks stay."""
    if not scope.states:
        return marked_outside(company, run_id)
    row = company.model_dump(mode="json", include={"region", "hq_state", "headquarters"})
    where = row_location(row, scope.resolve)
    reason = describe_outside(scope, where)
    if reason and _own_address_inside(scope, company):
        reason = None       # weak word against the company's own address: it stays eligible
    if scope.covers(where) and scope.found_away_from_home(where):
        company.region = scope.region
    marks = company.research_outcomes.get(OUTSIDE_KEY)
    marks = marks if isinstance(marks, dict) else {}
    if reason or run_id in marks:
        company.research_outcomes[OUTSIDE_KEY] = {**marks, run_id: reason}
    return reason


# Postal addresses the company's own site prints (search_provider.note_own_addresses, hybrid search only).
OWN_ADDRESSES_KEY = "_own_site_addresses"


def _own_address_inside(scope: RunScope, company: Any) -> bool:
    """Whether an unverified headquarters elsewhere is disputed by the company's own site, which prints an address
    in a state this run covers. A headquarters with supporting evidence is never disputed this way."""
    printed = (company.research_outcomes.get(OWN_ADDRESSES_KEY) or {}).get("items") or []
    if not any(scope.covers(Location("state", a.get("state"))) for a in printed if isinstance(a, dict)):
        return False
    from . import evidence_strength

    return evidence_strength.accepted_field_strength(
        company.model_dump(mode="json"), "headquarters") not in evidence_strength.SUPPORTED_CLASSES


def marked_outside(company: Any, run_id: Optional[str]) -> Optional[str]:
    """The reason recorded for this company in this run, if any."""
    outcomes = getattr(company, "research_outcomes", None) or {}
    marks = outcomes.get(OUTSIDE_KEY)
    return marks.get(run_id) if run_id and isinstance(marks, dict) else None


def run_scope(cfg: Any, region: Optional[str]) -> RunScope:
    """The scope of a run in `region`, read from the live config.

    A configured region covers its configured states. An unconfigured name that
    is itself one state ("TX", "Texas") covers that state. Any other name covers
    none, and only the same-search rule then applies.
    """
    resolve = getattr(cfg, "resolve_region", None)
    canonical = (resolve(region) if callable(resolve) else region) or ""
    configured = getattr(cfg, "region_states", None)

    def states_of(name: str) -> frozenset[str]:
        states: set[str] = set()
        if callable(configured):
            for raw in configured(name) or ():
                code = normalize_state(raw)
                if code:
                    states.add(code)
        if not states:
            single = normalize_state(name)
            if single:
                states.add(single)
        return frozenset(states)

    return RunScope(region=canonical, key=region_key(canonical), states=states_of(canonical),
                    resolve=resolve if callable(resolve) else None, states_of=states_of)
