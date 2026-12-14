"""Whether two records are the same company: one rule for every stage.

A company is known by more than its primary key. A rebrand leaves two domains
(``abnormalsecurity.com`` redirects to ``abnormal.ai``), and discovery can return
both in one answer, each under the company's name. The stored-company index
(``exclusion.ResearchedIndex``) already judges a candidate against what is stored;
this module judges records against *each other*, which is what a discovery batch
and a resumed run need, before research is paid for and again before a company
is scored.

Three keys identify a company, in order of strength:

  * its normalized domain;
  * a domain it is proven to own (``aliases.stored_aliases``: a redirect the new
    site confirms, or a stated change of name), never a guess;
  * its normalized name, and the legal name research accepted for it
    (``dedupe.normalize_name``: legal suffixes dropped, too-short names ignored).

Two records that share any key are one company. Nothing here reads the network or
the database, and a name alone is never trusted for a name too short to identify a
company (``dedupe.MIN_NAME_KEY_LEN``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from ..dedupe import normalize_domain, normalize_name

BY_DOMAIN = "domain"
BY_ALIAS = "alias"
BY_NAME = "name"


@dataclass(frozen=True)
class SameCompany:
    """``domain`` is the record already held; ``via`` is what the two share."""
    domain: str
    via: str


def _keys(domain: Optional[str], name: Optional[str], aliases: Iterable[str],
          legal_name: Optional[str]) -> dict[str, str]:
    """key -> what kind of key it is, for one record."""
    keys: dict[str, str] = {}
    own = normalize_domain(domain)
    if own:
        keys[f"d:{own}"] = BY_DOMAIN
    for alias in aliases or ():
        value = normalize_domain(alias)
        if value and f"d:{value}" not in keys:
            keys[f"d:{value}"] = BY_ALIAS
    for label in (name, legal_name):
        key = normalize_name(label)
        if key:
            keys.setdefault(f"n:{key}", BY_NAME)
    return keys


class IdentityRegistry:
    """The companies accepted so far, and a check for each next one."""

    def __init__(self) -> None:
        self._held: dict[str, tuple[str, str]] = {}      # key -> (holder's domain, kind of key it holds)

    def check(self, domain: Optional[str], name: Optional[str] = None, aliases: Iterable[str] = (),
              legal_name: Optional[str] = None) -> Optional[SameCompany]:
        """The held company this record is, or None. Holds nothing."""
        own = normalize_domain(domain)
        for key, kind in _keys(domain, name, aliases, legal_name).items():
            held = self._held.get(key)
            if held is None or normalize_domain(held[0]) == own:
                continue
            holder, holder_kind = held
            if kind == BY_NAME:
                return SameCompany(holder, BY_NAME)
            return SameCompany(holder, BY_ALIAS if BY_ALIAS in (kind, holder_kind) else BY_DOMAIN)
        return None

    def hold(self, domain: Optional[str], name: Optional[str] = None, aliases: Iterable[str] = (),
             legal_name: Optional[str] = None) -> None:
        holder = normalize_domain(domain) or str(domain or "")
        for key, kind in _keys(domain, name, aliases, legal_name).items():
            self._held.setdefault(key, (holder, kind))

    def claim(self, domain: Optional[str], name: Optional[str] = None, aliases: Iterable[str] = (),
              legal_name: Optional[str] = None) -> Optional[SameCompany]:
        """Hold the record unless it is a company already held; return that company instead."""
        found = self.check(domain, name, aliases, legal_name)
        if found is None:
            self.hold(domain, name, aliases, legal_name)
        return found


def researched_identity(company: Any) -> dict[str, Any]:
    """What research accepted about who a company is: its name, the legal name and the
    domains it is proven to own. Reads stored values only."""
    from ..aliases import stored_aliases

    outcomes = (company.get("research_outcomes") if isinstance(company, dict)
                else getattr(company, "research_outcomes", None)) or {}
    legal = outcomes.get("legal_name") if isinstance(outcomes, dict) else None
    value = legal.get("value") if isinstance(legal, dict) else None
    status = legal.get("status") if isinstance(legal, dict) else None
    accepted = isinstance(value, str) and status in (None, "accepted_and_mapped", "carried_forward")
    return {
        "name": company.get("name") if isinstance(company, dict) else getattr(company, "name", None),
        "legal_name": value if accepted else None,
        "aliases": stored_aliases(company),
    }
