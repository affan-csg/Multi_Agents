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


def region_key(raw: Any) -> str:
    """The comparison key for a discovery region name ("" when there is none)."""
    return _clean(str(raw)) if raw else ""


@dataclass(frozen=True)
class Location:
    """What a stored company row says about where the company is."""
    kind: str                    # "state" | "elsewhere" | "unlocated"
    state: Optional[str] = None  # set only when kind == "state"
    region: str = ""             # the stored discovery region key; not a location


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
    region = region_key(resolve(raw_region) if resolve and raw_region else raw_region)
    envelope = row.get("headquarters")
    value = envelope.get("value") if isinstance(envelope, dict) else None
    hq = value if isinstance(value, dict) else {}
    if is_us_country(hq.get("country")) is False:
        return Location("elsewhere", None, region)
    state = normalize_state(row.get("hq_state")) or normalize_state(hq.get("state"))
    if state:
        return Location("state", state, region)
    return Location("unlocated", None, region)


@dataclass(frozen=True)
class RunScope:
    """The states one discovery run covers, and the key of its search region."""
    region: str                  # canonical region name, as stored on companies
    key: str                     # comparison key of `region`
    states: frozenset[str]
    # Names a stored region the way this run names its own; None compares keys as stored.
    resolve: Optional[Callable[[Optional[str]], str]] = field(default=None, compare=False, repr=False)

    def covers(self, location: Location) -> bool:
        """A company whose stored state is one this run covers."""
        return location.kind == "state" and location.state in self.states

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
    if not scope.states:
        return None
    where = row_location(row, scope.resolve)
    if where.kind == "elsewhere":
        return "headquartered outside the United States"
    if where.kind == "state" and where.state not in scope.states:
        return f"headquartered in {US_STATES[where.state]}, outside the states this run covers"
    return None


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
    states: set[str] = set()
    configured = getattr(cfg, "region_states", None)
    if callable(configured):
        for raw in configured(canonical) or ():
            code = normalize_state(raw)
            if code:
                states.add(code)
    if not states:
        single = normalize_state(canonical)
        if single:
            states.add(single)
    return RunScope(region=canonical, key=region_key(canonical), states=frozenset(states),
                    resolve=resolve if callable(resolve) else None)
