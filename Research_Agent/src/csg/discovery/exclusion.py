"""Which discovered companies a run must not research again.

One classifier, used twice so the two can never disagree: before discovery is
accepted (the top-up loop in `discover.run_discovery`, so excluded companies do
not use up the requested target) and again after it (step 1b, the safety net for
a company another job saved in the meantime).

A candidate that matches a stored company is judged in this order:

  1. the run's own company (scored under this run id)   -> kept, as on a resume
  2. settled anywhere (qualified in any run, suppressed,
     disqualified)                                        -> excluded (``settled``)
     (disqualified only for the openings a region that
     does not cover its state saw: not settled at home)
  3. stored state is one this run covers, and a run that
     covers it has already researched the company          -> excluded
                                                             (``researched_in_state``)
     (one only found by a region that does not cover its
     state was never considered for its own state: it is
     eligible here, once, with its stored research reused;
     so is one no run ever scored and no region is
     recorded for)
  4. stored location unknown and the same search region
     already surfaced it                                  -> excluded
                                                             (``same_search_unlocated``)
  5. stored under this run's own region, wherever its
     headquarters turned out to be (another state, outside
     the US)                                              -> excluded
                                                             (``researched_in_region``)
  6. accepted headquarters outside this run's states      -> excluded
                                                             (``out_of_region``); an
                                                             outdated or low-confidence
                                                             one is checked on the
                                                             company's own site first
                                                             (``Decision.hq_doubt``)
  7. anything else (no known state, another region's or
     none)                                                -> eligible again
                                                             (``reeligible``): the
                                                             pre-existing behavior, with
                                                             its stored research reused

Rule 3 does not depend on qualification, score or tier. Rules 4 and 5 say nothing about
where the company is: a discovery region or a city hub is where Gemini looked, not
where a company is. They say that this region's search already researched it, and a
region is never researched twice for one company. A company stored under another
region, or under no region, is not claimed by them (``same_region`` needs a stored
region); the regions that cover its headquarters stay free to consider it.

The domain is the identity. A domain a company is proven to own (a stored alias) is the
same identity. A name is only a fallback and is honored only where a same-named company
could plausibly be the same company (see ``match``); stored companies that are aliases of
each other are one company, so a name they share is not ambiguous.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from .. import db
from ..aliases import stored_aliases
from ..dedupe import normalize_domain, normalize_name
from ..geo_scope import Location, RunScope, describe_outside, row_location

FRESH = "fresh"
OWN_RUN = "own_run"
REELIGIBLE = "reeligible"
EXCLUDED_SETTLED = "settled"
EXCLUDED_STATE = "researched_in_state"
EXCLUDED_SAME_SEARCH = "same_search_unlocated"
EXCLUDED_REGION = "researched_in_region"
EXCLUDED_OUTSIDE = "out_of_region"
EXCLUDED_SAME_BATCH = "same_company_in_batch"

ELIGIBLE = frozenset({FRESH, OWN_RUN, REELIGIBLE})
EXCLUDED = frozenset({EXCLUDED_SETTLED, EXCLUDED_STATE, EXCLUDED_SAME_SEARCH, EXCLUDED_REGION, EXCLUDED_OUTSIDE})

# Why a stored headquarters is not taken as settled where the company is.
DOUBT_OUTDATED = "outdated"
DOUBT_LOW_CONFIDENCE = "low_confidence"
# How long an accepted headquarters is relied on (the age at which research is refreshed, csg/refresh.py).
HQ_AGE_DAYS = 365

_COLUMNS = "domain,name,region,hq_state,headquarters,last_checked,status"
# The proven aliases live inside research_outcomes, which is far too large to read for every
# company: only the identity record is asked for.
_IDENTITY_COLUMN = "identity:research_outcomes->_identity"

# How many already-researched companies are named in a discovery prompt. Every
# candidate is still checked in code; the list only improves what Gemini returns.
DEFAULT_PROMPT_EXCLUDE_MAX = 300


def enabled() -> bool:
    """RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED (default on): off restores the single
    pre-discovery pass and the original duplicate rule."""
    return os.environ.get("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", "true").strip().lower() not in (
        "0", "false", "no", "off")


def prompt_exclude_max() -> int:
    try:
        return max(0, int(os.environ.get("RESEARCH_DISCOVERY_EXCLUDE_PROMPT_MAX", DEFAULT_PROMPT_EXCLUDE_MAX)))
    except ValueError:
        return DEFAULT_PROMPT_EXCLUDE_MAX


@dataclass(frozen=True)
class Stored:
    domain: str                  # as stored: what every foreign key points at
    name: Optional[str]
    name_key: str
    location: Location
    last_checked: Optional[str]
    aliases: tuple[str, ...] = ()      # domains this company is proven to own
    group: tuple[str, ...] = ()        # this company and every stored company it is the same as
    hq_doubt: Optional[str] = None     # DOUBT_*: the stored headquarters is worth checking again
    never_run: bool = False            # saved, but no run scored it and no region is recorded


@dataclass(frozen=True)
class Match:
    stored: Stored
    matched_by: str              # "domain" | "name"


@dataclass(frozen=True)
class Decision:
    verdict: str
    domain: str                  # the stored domain when matched, else the candidate's
    matched_by: Optional[str] = None
    unlocated: bool = False      # matched a company whose state is unknown
    # Eligible for now, but its stored headquarters is outside the run and in doubt (DOUBT_*).
    hq_doubt: Optional[str] = None
    outside: Optional[str] = None      # what the stored headquarters says, when it is outside the run
    at_home: bool = False              # its stored headquarters is in a state this run covers

    @property
    def eligible(self) -> bool:
        return self.verdict in ELIGIBLE


@dataclass
class ExclusionCounts:
    """Why candidates were left out before research, for the run result."""
    researched_in_state: int = 0
    same_search_unlocated: int = 0
    researched_in_region: int = 0
    settled: int = 0
    same_company_in_batch: int = 0   # a second record of a company this batch already holds
    unlocated_matches: int = 0   # eligible, but matched a company with no known state
    out_of_region: int = 0       # headquartered in a state (or country) this run does not cover
    headquarters_unconfirmed: int = 0    # nothing places it in the run, on its own site or in the look-up
    unsuitable: int = 0          # no customer of CSG's (csg/fit_screen.py)

    def add(self, decision: Decision) -> None:
        if decision.verdict == EXCLUDED_STATE:
            self.researched_in_state += 1
        elif decision.verdict == EXCLUDED_SAME_SEARCH:
            self.same_search_unlocated += 1
        elif decision.verdict == EXCLUDED_REGION:
            self.researched_in_region += 1
        elif decision.verdict == EXCLUDED_SETTLED:
            self.settled += 1
        elif decision.verdict == EXCLUDED_OUTSIDE:
            self.out_of_region += 1
        elif decision.verdict == REELIGIBLE and decision.unlocated:
            self.unlocated_matches += 1

    def add_location(self, basis: str) -> None:
        if basis == "unconfirmed":
            self.headquarters_unconfirmed += 1
        else:
            self.out_of_region += 1

    def location(self) -> dict[str, int]:
        return {k: v for k in ("out_of_region", "headquarters_unconfirmed", "unsuitable") if (v := getattr(self, k))}

    @property
    def excluded(self) -> int:
        return (self.researched_in_state + self.same_search_unlocated + self.researched_in_region
                + self.settled + self.same_company_in_batch + self.out_of_region + self.headquarters_unconfirmed
                + self.unsuitable)

    def as_dict(self) -> dict[str, int]:
        return {"researched_in_state": self.researched_in_state,
                "same_search_unlocated": self.same_search_unlocated,
                "researched_in_region": self.researched_in_region,
                "same_company_in_batch": self.same_company_in_batch,
                "settled": self.settled,
                **self.location()}


def _row_aliases(row: dict[str, Any]) -> tuple[str, ...]:
    """The domains a stored company is proven to own: the projected identity record, or
    the identity inside a full row."""
    identity = row.get("identity")
    if isinstance(identity, dict):
        found = [a for a in identity.get("aliases") or [] if isinstance(a, str) and a]
        return tuple(dict.fromkeys(a.lower() for a in found))
    return tuple(stored_aliases(row)) if isinstance(row.get("research_outcomes"), dict) else ()


def _hq_doubt(row: dict[str, Any], now: datetime) -> Optional[str]:
    """Whether the accepted headquarters is too old, or too weakly sourced, to leave a company out on its own."""
    envelope = row.get("headquarters")
    if not isinstance(envelope, dict):
        return None
    try:
        at = datetime.fromisoformat(str(envelope.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        at = None
    if at is not None:
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        if now - at > timedelta(days=HQ_AGE_DAYS):
            return DOUBT_OUTDATED
    return DOUBT_LOW_CONFIDENCE if envelope.get("confidence") == "low" else None


class ResearchedIndex:
    """Every stored company, indexed for matching one discovery run's candidates.

    `legacy=True` is the kill-switch mode: every domain or name match is judged
    only by the settled rule, exactly as before state-aware exclusion existed.
    """

    def __init__(self, rows: Iterable[dict[str, Any]], scope: RunScope, own: Iterable[str] = (),
                 *, legacy: bool = False) -> None:
        self.scope = scope
        self.legacy = legacy
        self._own = {normalize_domain(d) for d in own}
        self._by_domain: dict[str, Stored] = {}
        self._by_alias: dict[str, Stored] = {}
        self._by_name: dict[str, list[Stored]] = {}
        built: list[Stored] = []
        now = datetime.now(timezone.utc)
        for row in sorted(rows, key=lambda r: r["domain"]):
            key = normalize_name(row.get("name"))
            stored = Stored(row["domain"], row.get("name"), key, row_location(row, scope.resolve),
                            row.get("last_checked"), _row_aliases(row), hq_doubt=_hq_doubt(row, now),
                            never_run=row.get("status") == "discovered" and not row.get("region"))
            built.append(stored)
            self._by_domain.setdefault(normalize_domain(row["domain"]), stored)
        # Companies proven to be one (an alias that is itself a stored company) share a group.
        parent: dict[str, str] = {normalize_domain(s.domain): normalize_domain(s.domain) for s in built}

        def find(item: str) -> str:
            while parent[item] != item:
                parent[item] = parent[parent[item]]
                item = parent[item]
            return item

        for stored in built:
            for alias in stored.aliases:
                other = normalize_domain(alias)
                if other in parent:
                    parent[find(other)] = find(normalize_domain(stored.domain))
        members: dict[str, list[str]] = {}
        for stored in built:
            members.setdefault(find(normalize_domain(stored.domain)), []).append(stored.domain)
        for stored in built:
            grouped = replace(stored, group=tuple(sorted(members[find(normalize_domain(stored.domain))])))
            self._by_domain[normalize_domain(stored.domain)] = grouped
            for alias in stored.aliases:
                self._by_alias.setdefault(normalize_domain(alias), grouped)
            if grouped.name_key:
                self._by_name.setdefault(grouped.name_key, []).append(grouped)

    @classmethod
    def load(cls, conn: Any, scope: RunScope, own: Iterable[str] = (), *, legacy: bool = False) -> "ResearchedIndex":
        """One paged read of the whole `companies` table (see db.select_all), with each
        company's proven aliases when the database can project them."""
        try:
            rows = db.select_all(conn, "companies", key="domain", select=f"{_COLUMNS},{_IDENTITY_COLUMN}")
        except db.SupabaseError:
            rows = db.select_all(conn, "companies", key="domain", select=_COLUMNS)   # no aliases, never no index
        return cls(rows, scope, own, legacy=legacy)

    def __len__(self) -> int:
        return len(self._by_domain)

    def match(self, domain: Optional[str], name: Optional[str] = None) -> Optional[Match]:
        """The stored company this candidate is, if any.

        The normalized domain decides, then a domain the stored company is proven to
        own (an alias). A name is a fallback only, and only when: the stored company is
        not known to be in another state or outside the US (a same-named company
        elsewhere is a different company); and the name belongs to one company (an
        ambiguous name proves nothing; stored companies that are aliases of each other
        are one company).
        """
        stored = self._by_domain.get(normalize_domain(domain))
        if stored is not None:
            return Match(stored, "domain")
        if not self.legacy:
            stored = self._by_alias.get(normalize_domain(domain))
            if stored is not None:
                return Match(stored, "alias")
        key = normalize_name(name)
        if not key:
            return None
        named = self._by_name.get(key, [])
        if self.legacy:  # the original rule: the first stored company with that name
            return Match(named[0], "name") if named else None
        usable = [s for s in named if self._name_may_match(s)]
        return Match(usable[0], "name") if usable and len({s.group for s in usable}) == 1 else None

    def _name_may_match(self, stored: Stored) -> bool:
        if self.scope.same_region(stored.location):
            return True        # this region's own search surfaced it
        if stored.location.kind == "state":
            return self.scope.covers(stored.location)
        return stored.location.kind == "unlocated"

    def _researched_at_home(self, stored: Stored) -> bool:
        return self.scope.already_researched(stored.location) and not stored.never_run

    def decide(self, match: Optional[Match], candidate_domain: str, settled: set[str]) -> Decision:
        if match is None:
            return Decision(FRESH, candidate_domain)
        stored = match.stored
        base = {"domain": stored.domain, "matched_by": match.matched_by,
                "unlocated": stored.location.kind == "unlocated"}
        if normalize_domain(stored.domain) in self._own:
            return Decision(OWN_RUN, **base)
        if settled.intersection(stored.group or (stored.domain,)):
            return Decision(EXCLUDED_SETTLED, **base)
        if not self.legacy:
            if self._researched_at_home(stored):
                return Decision(EXCLUDED_STATE, **base)
            if self.scope.same_search(stored.location):
                return Decision(EXCLUDED_SAME_SEARCH, **base)
            if self.scope.same_region(stored.location):
                return Decision(EXCLUDED_REGION, **base)
            outside = describe_outside(self.scope, stored.location)
            if outside:
                return Decision(REELIGIBLE if stored.hq_doubt else EXCLUDED_OUTSIDE, **base,
                                hq_doubt=stored.hq_doubt, outside=outside)
        return Decision(REELIGIBLE, **base, at_home=self.scope.covers(stored.location))

    def classify(self, conn: Any, candidates: list[Any]) -> list[Decision]:
        """A decision per candidate (anything with `.domain` and `.name`), using one
        settled lookup for every company they matched."""
        matches = [self.match(c.domain, c.name) for c in candidates]
        away = {m.stored.domain for m in matches if m is not None and self.scope.covers(m.stored.location)
                and self.scope.found_away_from_home(m.stored.location)}
        settled = db.settled_domains(conn, sorted({d for m in matches if m is not None
                                                   for d in (m.stored.group or (m.stored.domain,))}), away)
        return [self.decide(m, c.domain, settled) for c, m in zip(candidates, matches)]

    def prompt_exclusions(self, limit: Optional[int] = None) -> list[tuple[str, str]]:
        """(name, domain) of the stored companies this run's discovery would
        exclude by location, most recently checked first, for the prompt hint."""
        cap = prompt_exclude_max() if limit is None else limit
        if cap <= 0 or self.legacy:
            return []
        chosen = [s for s in self._by_domain.values()
                  if s.domain not in self._own
                  and (self._researched_at_home(s) or self.scope.same_search(s.location)
                       or self.scope.same_region(s.location))]
        chosen.sort(key=lambda s: s.domain)
        chosen.sort(key=lambda s: s.last_checked or "", reverse=True)
        return [(s.name or s.domain.split(".")[0], s.domain) for s in chosen[:cap]]
