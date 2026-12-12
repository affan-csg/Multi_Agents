"""Which discovered companies a run must not research again.

One classifier, used twice so the two can never disagree: before discovery is
accepted (the top-up loop in `discover.run_discovery`, so excluded companies do
not use up the requested target) and again after it (step 1b, the safety net for
a company another job saved in the meantime).

A candidate that matches a stored company is judged in this order:

  1. the run's own company (scored under this run id)   -> kept, as on a resume
  2. settled anywhere (qualified in any run, suppressed,
     disqualified)                                        -> excluded (``settled``)
  3. stored state is one this run covers                  -> excluded
                                                             (``researched_in_state``)
  4. stored location unknown and the same search region
     already surfaced it                                  -> excluded
                                                             (``same_search_unlocated``)
  5. anything else (another state, outside the US, or
     unlocated under another region)                      -> eligible again
                                                             (``reeligible``): the
                                                             pre-existing behavior, with
                                                             its stored research reused

Rule 3 does not depend on qualification, score or tier. Rule 4 is kept apart from
rule 3 on purpose: it does not claim the company is in the state. A discovery
region or a city hub is where Gemini looked, not where a company is.

The domain is the identity. A name is only a fallback and is honored only where a
same-named company could plausibly be the same company (see ``match``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from .. import db
from ..dedupe import normalize_domain, normalize_name
from ..geo_scope import Location, RunScope, row_location

FRESH = "fresh"
OWN_RUN = "own_run"
REELIGIBLE = "reeligible"
EXCLUDED_SETTLED = "settled"
EXCLUDED_STATE = "researched_in_state"
EXCLUDED_SAME_SEARCH = "same_search_unlocated"

ELIGIBLE = frozenset({FRESH, OWN_RUN, REELIGIBLE})
EXCLUDED = frozenset({EXCLUDED_SETTLED, EXCLUDED_STATE, EXCLUDED_SAME_SEARCH})

_COLUMNS = "domain,name,region,hq_state,headquarters,last_checked"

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

    @property
    def eligible(self) -> bool:
        return self.verdict in ELIGIBLE


@dataclass
class ExclusionCounts:
    """Why candidates were left out before research, for the run result."""
    researched_in_state: int = 0
    same_search_unlocated: int = 0
    settled: int = 0
    unlocated_matches: int = 0   # eligible, but matched a company with no known state

    def add(self, decision: Decision) -> None:
        if decision.verdict == EXCLUDED_STATE:
            self.researched_in_state += 1
        elif decision.verdict == EXCLUDED_SAME_SEARCH:
            self.same_search_unlocated += 1
        elif decision.verdict == EXCLUDED_SETTLED:
            self.settled += 1
        elif decision.verdict == REELIGIBLE and decision.unlocated:
            self.unlocated_matches += 1

    @property
    def excluded(self) -> int:
        return self.researched_in_state + self.same_search_unlocated + self.settled

    def as_dict(self) -> dict[str, int]:
        return {"researched_in_state": self.researched_in_state,
                "same_search_unlocated": self.same_search_unlocated,
                "settled": self.settled}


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
        self._by_name: dict[str, list[Stored]] = {}
        for row in sorted(rows, key=lambda r: r["domain"]):
            key = normalize_name(row.get("name"))
            stored = Stored(row["domain"], row.get("name"), key, row_location(row), row.get("last_checked"))
            self._by_domain.setdefault(normalize_domain(row["domain"]), stored)
            if key:
                self._by_name.setdefault(key, []).append(stored)

    @classmethod
    def load(cls, conn: Any, scope: RunScope, own: Iterable[str] = (), *, legacy: bool = False) -> "ResearchedIndex":
        """One paged read of the whole `companies` table (see db.select_all)."""
        return cls(db.select_all(conn, "companies", key="domain", select=_COLUMNS), scope, own, legacy=legacy)

    def __len__(self) -> int:
        return len(self._by_domain)

    def match(self, domain: Optional[str], name: Optional[str] = None) -> Optional[Match]:
        """The stored company this candidate is, if any.

        The normalized domain decides. A name is a fallback only, and only when:
        the stored company is not known to be in another state or outside the US
        (a same-named company elsewhere is a different company); and exactly one
        stored company has that name key (an ambiguous name proves nothing).
        """
        stored = self._by_domain.get(normalize_domain(domain))
        if stored is not None:
            return Match(stored, "domain")
        key = normalize_name(name)
        if not key:
            return None
        named = self._by_name.get(key, [])
        if self.legacy:  # the original rule: the first stored company with that name
            return Match(named[0], "name") if named else None
        usable = [s for s in named if self._name_may_match(s)]
        return Match(usable[0], "name") if len(usable) == 1 else None

    def _name_may_match(self, stored: Stored) -> bool:
        if stored.location.kind == "state":
            return self.scope.covers(stored.location)
        return stored.location.kind == "unlocated"

    def decide(self, match: Optional[Match], candidate_domain: str, settled: set[str]) -> Decision:
        if match is None:
            return Decision(FRESH, candidate_domain)
        stored = match.stored
        base = {"domain": stored.domain, "matched_by": match.matched_by,
                "unlocated": stored.location.kind == "unlocated"}
        if normalize_domain(stored.domain) in self._own:
            return Decision(OWN_RUN, **base)
        if stored.domain in settled:
            return Decision(EXCLUDED_SETTLED, **base)
        if not self.legacy:
            if self.scope.covers(stored.location):
                return Decision(EXCLUDED_STATE, **base)
            if self.scope.same_search(stored.location):
                return Decision(EXCLUDED_SAME_SEARCH, **base)
        return Decision(REELIGIBLE, **base)

    def classify(self, conn: Any, candidates: list[Any]) -> list[Decision]:
        """A decision per candidate (anything with `.domain` and `.name`), using one
        settled lookup for every company they matched."""
        matches = [self.match(c.domain, c.name) for c in candidates]
        settled = db.settled_domains(conn, sorted({m.stored.domain for m in matches if m is not None}))
        return [self.decide(m, c.domain, settled) for c, m in zip(candidates, matches)]

    def prompt_exclusions(self, limit: Optional[int] = None) -> list[tuple[str, str]]:
        """(name, domain) of the stored companies this run's discovery would
        exclude by location, most recently checked first, for the prompt hint."""
        cap = prompt_exclude_max() if limit is None else limit
        if cap <= 0 or self.legacy:
            return []
        chosen = [s for s in self._by_domain.values()
                  if s.domain not in self._own
                  and (self.scope.covers(s.location) or self.scope.same_search(s.location))]
        chosen.sort(key=lambda s: s.domain)
        chosen.sort(key=lambda s: s.last_checked or "", reverse=True)
        return [(s.name or s.domain.split(".")[0], s.domain) for s in chosen[:cap]]
