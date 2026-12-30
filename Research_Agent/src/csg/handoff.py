"""Whether a company advances to Outreach, and what a reviewer should know.

Two decisions use it: automatic qualification, and whether a company is
reported ready for the Outreach hand-off.

The Top-N cap decides advancement. A run ranks its Tier A/B companies (not
disqualified, score lineage recorded) by the existing score order and takes the
first N (``select_top_n``, the configured ``auto_qualify_top_n`` or the run's
own Top N). That one selection is recorded once (``advancement``) and read by
every later stage -- qualification, contact lookup, the Outreach import, campaign
preparation, the company page and the exports -- so none of them picks its own
set. A selected company advances: its contacts are looked up, it is qualified,
and it is handed to Outreach. The evidence, qualification, contact and job-data
checks below no longer block it. They still run, and what they find travels with
the decision as ``advisories`` so a person reviewing the draft can see it. A
Tier A/B company outside the selection keeps the full readiness rule below.
Nothing here changes a score, a tier, a stored record or the qualification
criteria, and no evidence is re-labelled as verified.

Weak research changes only what happens to its drafts, never whether it
advances: ``Decision.review_required`` tells Outreach to hold them for a person.

Every other company keeps the full readiness rule: contacts alone never make
it ready, and a company that fails a check is left for a person to review.

The evidence thresholds are the ones the research quality report uses for
"usable with review".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from . import db, evidence_strength, geo_scope, recipients, snapshots
from .job_outcomes import readable_notes
from .models import Company, JobPosting
from .nav_labels import is_navigation_label

ADVANCING_TIERS = ("A", "B")
# The tier-based Top-N modes: every company of these tiers is selected, with no cap. "A", "AB" and "ABC" are what a
# run asks for; the tiers themselves are the ones scoring assigned (``score_row["tier"]``), never recomputed.
TIER_MODES: dict[str, tuple[str, ...]] = {"A": ("A",), "AB": ("A", "B"), "ABC": ("A", "B", "C")}
# Tier C is selectable only through the "ABC" mode: a custom count, a refill and every other reader of
# ``advances`` keep to ADVANCING_TIERS. A company of any of these tiers advances once a recorded selection names it.
SELECTABLE_TIERS = TIER_MODES["ABC"]
ADVANCEMENT_KEY = "advancement"   # the job checkpoint that records a run's selection
# Companies a person added to a run's Top N after the fact, to take the places of selected companies that have
# no usable email (``csg.refill``). A separate, append-only record: the original selection above is never
# edited. ``advancement`` and ``selection_state`` read the two together; ``recorded_checkpoint`` is the original.
REFILL_KEY = "advancement_refill"
# Tier C companies a person added to a run's selection after it was recorded (``csg.tier_c``): a run that selected
# Tier A/B only (or a count) can still hand its Tier C companies over. Also its own append-only record; the original
# selection is never edited, and a company named here is read as selected in the "ABC" mode (see ``_tiers_for``).
TIER_C_KEY = "advancement_tier_c"
# Advisory codes that mean the research behind a company is weak, incomplete,
# contradicted or conflicting. A Tier A/B company carrying one still advances,
# but Outreach holds its drafts for a person (`needs_review`) instead of
# letting them become sendable. A missing contact or qualification is not one.
EVIDENCE_REVIEW_CODES = frozenset({
    "research_coverage_low", "research_evidence_weak",
    "research_contradicted_by_source",
    "navigation_text_in_research", "job_data_conflict", "company_missing",
})
# Thin or weakly sourced research is something to read, not a reason to hold a company:
# a value the model reported with a source URL is accepted on the first answer, so
# these two codes are shown as advisories and never block advancement, qualification,
# readiness or the release of contacts (`decide` keeps them out of `reasons`). They still
# set `review_required`, so Outreach keeps the drafts for a person to read before anything
# is sendable. Contradiction, menu text, job-data conflicts and a missing company record
# additionally block readiness.
ADVISORY_ONLY_CODES = frozenset({"research_coverage_low", "research_evidence_weak"})
# No usable contact email. This is a note about what a person still has to do (find or type in a contact), never a
# reason to hold a company back: research, scoring and qualification do not depend on Hunter finding an address, so a
# company without one advances to Outreach all the same and waits there in Manual Review as "Contact needed".
NEEDS_CONTACT_CODE = "no_contact_email"
# Findings that are shown as notes and never hold anyone: thin research (which also keeps drafts for a person to read,
# see EVIDENCE_REVIEW_CODES) and a missing contact (which does not: it only waits for a contact).
NOTE_ONLY_CODES = ADVISORY_ONLY_CODES | {NEEDS_CONTACT_CODE}
MIN_CORE_COVERAGE = 0.75
MIN_SUPPORTED_SHARE = 0.40
_ACCEPTED = ("accepted_and_mapped", "carried_forward")


def _reason(code: str, detail: str) -> dict[str, str]:
    return {"code": code, "detail": detail}


def research_reasons(company: Company) -> list[dict[str, str]]:
    """Why the stored company research is not adequate evidence."""
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    status = {name: (row or {}).get("status") for name, row in outcomes.items()
              if not name.startswith("_") and isinstance(row, dict)}
    applicable = [f for f in evidence_strength.CORE_FIELDS if status.get(f) != "not_applicable"]
    # Reading the cited pages can refute an accepted field; it then counts
    # neither as covered nor as supported.
    refuted = {f: found for f, s in status.items() if s in _ACCEPTED
               and (found := evidence_strength.page_refutation(data, f))}
    accepted_core = [f for f in applicable if status.get(f) in _ACCEPTED and f not in refuted]
    coverage = len(accepted_core) / len(applicable) if applicable else 0.0
    accepted = [f for f, s in status.items() if s in _ACCEPTED]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    supported = (sum(c in evidence_strength.SUPPORTED_CLASSES for c in classes.values()) / len(classes)
                 if classes else 0.0)
    reasons = []
    if coverage < MIN_CORE_COVERAGE:
        missing = sorted(set(applicable) - set(accepted_core))
        reasons.append(_reason("research_coverage_low",
                               f"{len(accepted_core)} of {len(applicable)} core facts are accepted; "
                               f"missing: {', '.join(missing)}"))
    if supported < MIN_SUPPORTED_SHARE:
        dated = sorted(f for f, c in classes.items() if c == "historical_only")
        reasons.append(_reason("research_evidence_weak",
                               f"only {supported:.0%} of accepted facts rest on authoritative or "
                               "confirmed sources"
                               + (f"; stated only by out-of-date sources: {', '.join(dated)}"
                                  if dated else "")))
    contradicted = sorted(f for f, found in refuted.items() if found == "contradicted")
    if contradicted:
        reasons.append(_reason("research_contradicted_by_source",
                               f"the cited page disagrees with the stored: {', '.join(contradicted)}"))
    navigation = sorted(f for f, c in classes.items() if c == "navigation_text")
    if navigation:
        reasons.append(_reason("navigation_text_in_research",
                               f"website menu text is stored as: {', '.join(navigation)}"))
    return reasons


def job_data_reasons(company: Company, current: Iterable[JobPosting]) -> list[dict[str, str]]:
    """Unresolved conflicts in the hiring data. Missing data is not a conflict."""
    current = list(current)
    junk = [p.title for p in current if is_navigation_label(p.title)]
    if junk:
        return [_reason("job_data_conflict", f"menu labels are counted as jobs: {', '.join(junk[:3])}")]
    if current:
        return []
    open_roles = (company.research_outcomes or {}).get("open_roles") or {}
    if "conflict:" in (company.job_discovery_notes or ""):
        # The stored note opens with a machine slug (outcome=...); a person reads its label.
        return [_reason("job_data_conflict", readable_notes(company.job_discovery_notes) or "")]
    if company.hiring_signal in ("none", "confirmed") and open_roles.get("status") in _ACCEPTED \
            and open_roles.get("value"):
        return [_reason("job_data_conflict",
                        "research reports open roles but no current posting was confirmed")]
    return []


def hold_reasons(conn: Any, company: Company, score_row: Optional[dict[str, Any]],
                 run_id: Optional[str] = None) -> list[dict[str, str]]:
    """Why this scored company must not be qualified or handed off automatically."""
    reasons = []
    if snapshots.lineage_missing(score_row):
        reasons.append(_reason("score_lineage_missing", "the score's input snapshot was not recorded"))
    outside = geo_scope.marked_outside(company, run_id)
    if outside:
        reasons.append(_reason("out_of_region", outside))
    reasons += research_reasons(company)
    reasons += job_data_reasons(company, db.get_validated_postings(conn, company.domain, run_id=run_id))
    return reasons


# Company facts a qualification summary may cite. People are left out: naming
# them is not needed to describe a hiring need.
_CITABLE_FIELDS = ("industry", "description", "services", "employee_range", "revenue", "funding",
                   "parent_company", "technology_stack", "growth_signals", "hiring_trends")


def citable_facts(company: Optional[Company]) -> Optional[dict[str, Any]]:
    """Research strong enough to inform a qualification: accepted fields on
    authoritative or confirmed evidence, plus what current postings state."""
    if company is None:
        return None
    data = company.model_dump(mode="json")
    outcomes = data.get("research_outcomes") or {}
    facts = []
    for name in _CITABLE_FIELDS:
        outcome = outcomes.get(name) or {}
        if outcome.get("status") not in _ACCEPTED:
            continue
        if evidence_strength.accepted_field_strength(data, name) not in evidence_strength.SUPPORTED_CLASSES:
            continue
        evidence = evidence_strength._field_evidence(data, name, outcome)
        values = evidence_strength._field_values(outcome, evidence, name)
        source = next((e.get("source_url") for e in evidence if e.get("source_url")), None)
        if values and source:
            facts.append({"field": name, "values": [v[:240] for v in values[:4]], "source_url": source})
    jobs = outcomes.get("_job_intelligence") or {}
    hiring = {key: jobs[key] for key in ("open_roles", "technical_roles", "practice_areas",
                                         "open_over_60_days") if key in jobs}
    if jobs.get("technologies"):
        hiring["technologies"] = [{"name": t["name"], "postings": t["postings"]}
                                  for t in jobs["technologies"][:10]]
    if not facts and not hiring:
        return None
    return {**({"facts": facts} if facts else {}), **({"from_current_postings": hiring} if hiring else {})}


def advances(score_row: Optional[dict[str, Any]], tiers: tuple[str, ...] = ADVANCING_TIERS) -> bool:
    """True when this run's own score makes the company a candidate for the Top-N
    selection: Tier A or B on this run's score (``tiers`` widens that only for the
    "ABC" tier mode and for a company a recorded selection already names).

    A disqualified score is an ICP exclusion, not a classification, and a score
    whose input snapshot was never recorded is never qualified or handed over
    (snapshots.lineage_missing), so neither is a candidate. A company a run only
    matched has no score of its own in that run. Being a candidate does not by
    itself advance a company: only the run's selection does (``select_top_n``).
    """
    if not score_row:
        return False
    if score_row.get("disqualified") or (score_row.get("metrics") or {}).get("disqualified"):
        return False
    if snapshots.lineage_missing(score_row):
        return False
    return score_row.get("tier") in tiers


def select_top_n(rows: Iterable[dict[str, Any]], top_n: int, *,
                 usable: Optional[Any] = None,
                 tiers: Optional[str] = None,
                 limit: Optional[int] = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The run's Top-N selection: ``(selected, beyond_cap)``.

    ``rows`` are the run's score rows in the existing ranking order (score,
    highest first -- ``db.get_scores``). Candidates are the Tier A/B rows that
    ``advances``; ``usable(row)``, when given, may drop one that cannot be
    processed at all (no stored company record) without it taking a place. The
    first ``top_n`` candidates are selected; the rest are returned as
    ``beyond_cap`` so they stay visible in the research results. Tier C and D
    are never candidates. This is the only place the cap is applied.

    ``tiers`` ("A", "AB" or "ABC") replaces the cap with a tier: every candidate of those tiers is selected, in
    the same rank order, and ``top_n`` is not used. A Tier B company a Tier A selection leaves out is
    ``beyond_cap`` like any other candidate that was not selected. The tier is the one scoring assigned. Tier C is
    a candidate only for "ABC"; without it (a count, "A", "AB") Tier C and D are never candidates.
    """
    wanted = None
    candidate_tiers = ADVANCING_TIERS
    if tiers is not None:
        if tiers not in TIER_MODES:
            raise ValueError(f"unknown tier selection {tiers!r}: use one of {sorted(TIER_MODES)}")
        wanted = TIER_MODES[tiers]
        candidate_tiers = tuple(dict.fromkeys(ADVANCING_TIERS + wanted))
    selected: list[dict[str, Any]] = []
    beyond: list[dict[str, Any]] = []
    for row in rows:
        if not advances(row, candidate_tiers) or (usable is not None and not usable(row)):
            continue
        if wanted is not None:
            room = limit is None or len(selected) < max(int(limit), 0)
            (selected if row.get("tier") in wanted and room else beyond).append(row)
        else:
            (selected if len(selected) < max(int(top_n), 0) else beyond).append(row)
    return selected, beyond


class SelectionReadError(RuntimeError):
    """The store holding a run's recorded selection could not be read, so whether
    the run already has one is unknown. Never treated as "none recorded"."""


def recorded_checkpoint(conn: Any, run_id: Optional[str], *, strict: bool = False) -> Optional[dict[str, Any]]:
    """The run's recorded selection checkpoint ({"status", "payload"}), or None
    when none was recorded.

    ``strict=False`` (readers that only *consume* a selection: the company page,
    exports) also answers None when the store cannot be read: no selection known
    means the full readiness rule, which fails closed. Anything that might
    *create or replace* a selection must pass ``strict=True``: a read error then
    raises ``SelectionReadError`` instead of looking like a new run."""
    if not run_id:
        return None
    try:
        from . import jobs
        return jobs.get_run_checkpoint(conn, run_id, ADVANCEMENT_KEY)
    except Exception as exc:
        if strict:
            raise SelectionReadError(
                f"could not read the recorded selection of run {run_id}: {type(exc).__name__}: {exc}") from exc
        return None


RUN_TIERS_KEY = "run_tiers"


def record_run_tiers(conn: Any, run_id: str, tiers: str, checkpoint_save: Optional[Any] = None) -> None:
    """Remember the tiers a run was started with, so a run that stopped after scoring (Top N 0) can be continued
    with the same choice. A convenience only, never a selection: failing to store it changes nothing."""
    try:
        if checkpoint_save is not None:
            checkpoint_save(RUN_TIERS_KEY, "done", {"tiers": tiers})
        else:
            from . import jobs
            jobs.record_run_checkpoint(conn, run_id, RUN_TIERS_KEY, {"tiers": tiers})
    except Exception as exc:
        print(f"  [WARN] could not record the run's tier choice: {type(exc).__name__}: {exc}")


def run_tiers(conn: Any, run_id: Optional[str]) -> Optional[str]:
    """The tier mode ("A", "AB", "ABC") the run was started with or selected in, or None when nothing says so.
    Read in order: the recorded selection, the choice stored at the start, the discovery job's own request. A
    selection by count is of Tier A and B. Never guessed: a run with no record answers None."""
    if not run_id:
        return None
    try:
        payload = (recorded_checkpoint(conn, run_id) or {}).get("payload") or {}
        if isinstance(payload.get("domains"), list):
            return payload.get("tiers") if payload.get("tiers") in TIER_MODES else "AB"
        from . import jobs
        stored = ((jobs.get_run_checkpoint(conn, run_id, RUN_TIERS_KEY) or {}).get("payload") or {}).get("tiers")
        if stored in TIER_MODES:
            return stored
        for job in conn.select(jobs.TABLE, run_id=f"eq.{run_id}", kind="eq.discover", order="created_at.desc",
                               select="request_payload", limit=5):
            asked = (job.get("request_payload") or {}).get("auto_qualify_tiers")
            if asked in TIER_MODES:
                return asked
    except Exception:
        return None
    return None


def manual_tiers(conn: Any, run_id: str) -> list[str]:
    """The tiers a qualification or contact search covers when the person names none: the run's own choice, or
    Tier A and B (the earlier default) for a run that records none."""
    return list(TIER_MODES[run_tiers(conn, run_id) or "AB"])


def refilled_domains(conn: Any, run_id: Optional[str], *, strict: bool = False) -> list[str]:
    """The companies a person added to the run's Top N (``csg.refill``), in the order they were added.

    Only ever read next to a recorded selection. A store that cannot be read raises ``SelectionReadError``
    when ``strict``; otherwise it answers none, so fewer companies advance, never more."""
    return _accumulated_domains(conn, run_id, REFILL_KEY, "added companies", strict)


def tier_c_domains(conn: Any, run_id: Optional[str], *, strict: bool = False) -> list[str]:
    """The Tier C companies added to the run's selection after it was recorded (``csg.tier_c``), in the order they
    were added. Same rules as ``refilled_domains``: read only next to a recorded selection, and a store that cannot
    be read answers none (or raises when ``strict``), so fewer companies advance, never more."""
    return _accumulated_domains(conn, run_id, TIER_C_KEY, "Tier C additions", strict)


def _accumulated_domains(conn: Any, run_id: Optional[str], key: str, what: str, strict: bool) -> list[str]:
    if not run_id:
        return []
    try:
        from . import jobs
        found = jobs.list_run_checkpoints(conn, run_id, key)
    except Exception as exc:
        if strict:
            raise SelectionReadError(
                f"could not read the {what} of run {run_id}: {type(exc).__name__}: {exc}") from exc
        return []
    added: list[str] = []
    for checkpoint in found:
        for domain in (checkpoint.get("payload") or {}).get("domains") or []:
            if isinstance(domain, str) and domain not in added:
                added.append(domain)
    return added


class Advancement(frozenset):
    """The domains a run selected, with how it chose them: ``tiers`` is the recorded tier mode ("A", "AB",
    "ABC"), None for a count; ``tier_c`` is the Tier C companies added after the selection was recorded. It behaves
    as the plain set of domains everywhere; ``selected_tiers`` reads the mode that applies to one company."""
    tiers: Optional[str] = None
    tier_c: frozenset = frozenset()

    def __new__(cls, domains: Iterable[str] = (), tiers: Optional[str] = None,
                tier_c: Iterable[str] = ()) -> "Advancement":
        self = super().__new__(cls, domains)
        self.tiers = tiers if isinstance(tiers, str) else None
        self.tier_c = frozenset(tier_c)
        return self

    def tiers_for(self, domain: str) -> Optional[str]:
        return _tiers_for(self.tiers, self.tier_c, domain)


def _tiers_for(tiers: Optional[str], tier_c: frozenset, domain: str) -> Optional[str]:
    """The tier mode that applies to one company: a Tier C company added to the selection on its own is read as the
    "ABC" mode (the only one that lets a recorded Tier C company advance); everyone else as the recorded mode."""
    return "ABC" if domain in tier_c else tiers


def selected_tiers(chosen: Optional[frozenset], domain: Optional[str] = None) -> Optional[str]:
    """The tier mode a recorded selection was made in (see ``Advancement``); None for a count or no selection.
    With ``domain``, the mode that applies to that company (see ``_tiers_for``)."""
    if domain is not None and isinstance(chosen, Advancement):
        return chosen.tiers_for(domain)
    return getattr(chosen, "tiers", None)


def advancement(conn: Any, run_id: Optional[str], *, strict: bool = False) -> Optional[frozenset[str]]:
    """The domains the run selected for advancement, or None when none was
    recorded (a run that never selected, or -- unless ``strict`` -- a store that
    cannot be read). None means "no selection known": every company is then
    judged by the full readiness rule, never by tier. An empty set is a recorded
    selection of nobody. Companies added by a refill (``refilled_domains``) and Tier C companies added to the
    selection (``tier_c_domains``) advance like selected ones."""
    payload = (recorded_checkpoint(conn, run_id, strict=strict) or {}).get("payload") or {}
    domains = payload.get("domains")
    if not isinstance(domains, list):
        return None
    extended = tier_c_domains(conn, run_id, strict=strict)
    return Advancement([*domains, *refilled_domains(conn, run_id, strict=strict), *extended],
                       tiers=payload.get("tiers"), tier_c=extended)


@dataclass(frozen=True)
class SelectionState:
    """What is known about a run's recorded selection, for pages and exports.

    ``recorded``: the run has one (``domains``). ``none``: the store was read and the
    run has never recorded one. ``unreadable``: the store could not be read, so it is
    unknown -- a different thing from ``none``, and shown as such."""
    status: str
    domains: frozenset = frozenset()
    error: Optional[str] = None
    tiers: Optional[str] = None     # the recorded tier mode, when the run chose by tier
    tier_c: frozenset = frozenset()  # Tier C companies added to the selection after it was recorded

    def includes(self, domain: str) -> bool:
        return self.status == "recorded" and domain in self.domains

    def tiers_for(self, domain: str) -> Optional[str]:
        return _tiers_for(self.tiers, self.tier_c, domain)


def selection_state(conn: Any, run_id: Optional[str]) -> SelectionState:
    if not run_id:
        return SelectionState("none")
    try:
        checkpoint = recorded_checkpoint(conn, run_id, strict=True)
    except SelectionReadError as exc:
        return SelectionState("unreadable", error=str(exc))
    domains = ((checkpoint or {}).get("payload") or {}).get("domains")
    if not isinstance(domains, list):
        return SelectionState("none")
    try:
        tiers = checkpoint["payload"].get("tiers")
        extended = tier_c_domains(conn, run_id, strict=True)
        return SelectionState("recorded", frozenset(domains) | frozenset(refilled_domains(conn, run_id, strict=True))
                              | frozenset(extended),
                              tiers=tiers if isinstance(tiers, str) else None, tier_c=frozenset(extended))
    except SelectionReadError as exc:
        return SelectionState("unreadable", error=str(exc))


@dataclass
class Selection:
    """A run's Top-N selection: who advances, who is beyond the cap."""
    run_id: str
    top_n: int
    selected: list[dict[str, Any]]
    beyond: list[dict[str, Any]]
    missing: dict[str, Any]         # candidates that cannot be selected, with why (no stored record, outside the run)
    reused: bool                    # True when it was already recorded and is being kept
    # The exact company list of a selection that was already recorded. It is the list
    # itself, never rebuilt from today's score rows: a score row that has since been
    # removed or changed does not remove (or add) a company.
    recorded_domains: Optional[list[str]] = None
    # "A", "AB" or "ABC" when the selection was every company of those tiers rather than the first N; None for a count.
    tiers: Optional[str] = None

    @property
    def domains(self) -> list[str]:
        if self.recorded_domains is not None:
            return list(self.recorded_domains)
        return [r["domain"] for r in self.selected]

    def payload(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "top_n": self.top_n, "domains": self.domains,
                "beyond_cap": [r["domain"] for r in self.beyond],
                **({"tiers": self.tiers} if self.tiers else {})}


def select_run(conn: Any, run_id: str, top_n: int, *, rows: Optional[list[dict[str, Any]]] = None,
               recorded: Optional[dict[str, Any]] = None, tiers: Optional[str] = None,
               limit: Optional[int] = None) -> Selection:
    """The one place a run's selection is made, for every entry point.

    A selection already recorded for the run is kept as it is, whatever ``top_n``
    now says (a resumed run, or a later call with a different N). Otherwise the
    run's scores are ranked as stored (score, highest first) and ``select_top_n``
    takes the first ``top_n`` Tier A/B candidates that have a stored company; with ``tiers`` it takes every
    candidate of those tiers instead, at most ``limit`` of them when one is given (``top_n`` is then the number
    selected)."""
    from . import db

    rows = db.get_scores(conn, run_id) if rows is None else rows
    kept = ((recorded or {}).get("payload") or {}).get("domains")
    if isinstance(kept, list):
        # A recorded selection is final: its list is returned exactly as stored, in its
        # order, whatever the score rows say now. ``selected`` carries the rows that still
        # exist (for the notes shown about them); a recorded company with no score row is
        # reported in ``missing``, never dropped.
        by_domain = {r["domain"]: r for r in rows}
        chosen = set(kept)
        unscored = {d: [{"code": "score_record_missing",
                         "detail": "recorded in the run's selection, but its score record is missing"}]
                    for d in kept if d not in by_domain}
        mode = recorded["payload"].get("tiers")
        wider = TIER_MODES.get(mode, ()) if isinstance(mode, str) else ()
        rest = [r for r in rows if r["domain"] not in chosen and advances(r, (*ADVANCING_TIERS, *wider))]
        # Left out for where it is, not for its rank: said the same way as when the selection was made.
        outside = db.outside_marks(conn, run_id, [r["domain"] for r in rest])
        return Selection(run_id, int(recorded["payload"].get("top_n") or len(kept)),
                         [by_domain[d] for d in kept if d in by_domain],
                         [r for r in rest if r["domain"] not in outside],
                         {**unscored, **{d: [_reason("out_of_region", why)] for d, why in outside.items()}}, True,
                         recorded_domains=list(kept), tiers=mode)
    missing: dict[str, Any] = {}

    def has_company(row: dict[str, Any]) -> bool:
        company = db.get_company(conn, row["domain"])
        if company is None:
            missing[row["domain"]] = [{"code": "company_missing", "detail": "no stored company record"}]
            return False
        outside = geo_scope.marked_outside(company, run_id)
        if outside:          # takes no place in the selection, so nothing is spent on it
            missing[row["domain"]] = [_reason("out_of_region", outside)]
            return False
        return True

    selected, beyond = select_top_n(rows, top_n, usable=has_company, tiers=tiers, limit=limit)
    return Selection(run_id, len(selected) if tiers else int(top_n), selected, beyond, missing, False, tiers=tiers)


def record_selection(conn: Any, selection: Selection, checkpoint_save: Optional[Any] = None) -> bool:
    """Record a new selection once. Through the running job's checkpoint store
    when there is one (returns that store's answer, False meaning the job lost
    its lease), otherwise as a run-level record. Raises if it cannot be stored."""
    if selection.reused:
        return True
    if checkpoint_save is not None:
        return bool(checkpoint_save(ADVANCEMENT_KEY, "done", selection.payload()))
    from . import jobs
    jobs.record_run_checkpoint(conn, selection.run_id, ADVANCEMENT_KEY, selection.payload())
    return True


def record_or_adopt(conn: Any, run_id: str, top_n: int, selection: Selection,
                    checkpoint_save: Optional[Any] = None) -> tuple[Selection, bool]:
    """Record ``selection`` once and return the selection that is actually
    recorded for the run, with whether the write is good (False: the job lost its
    lease).

    The database keeps a run's first recorded selection (migration 019): a second
    writer is refused. When a write fails, the run is read back strictly; if a
    selection is there (this writer lost a race) that one is adopted as it stands
    -- never replaced, never recomputed. If nothing is there, or the store cannot
    be read, the original error is raised and nothing is handed over."""
    try:
        return selection, record_selection(conn, selection, checkpoint_save)
    except Exception as exc:
        try:
            winner = recorded_checkpoint(conn, run_id, strict=True)
        except SelectionReadError:
            raise exc
        if winner is None:
            raise
        adopted = select_run(conn, run_id, top_n, recorded=winner)
        if not adopted.reused:
            raise
        return adopted, True


@dataclass(frozen=True)
class Decision:
    ready: bool
    reasons: list[dict[str, str]]
    # What the readiness checks found for a company that advances on its tier
    # anyway. Informational: they never block it.
    advisories: list[dict[str, str]] = field(default_factory=list)
    # True when the company is ready because the run selected it (Top N), not
    # because every readiness check passed.
    advanced: bool = False
    # What is known about the run's recorded selection: "recorded", "none" (the run never
    # recorded one) or "unreadable" (the store could not be read; see SelectionState).
    selection: str = "none"

    @property
    def review_required(self) -> bool:
        """True when a company that advances rests on weak or insufficient
        research, so its drafts need a person's review before they are sendable."""
        return any(a["code"] in EVIDENCE_REVIEW_CODES for a in self.advisories)

    def payload(self) -> dict[str, Any]:
        return {"ready": self.ready, "reasons": self.reasons, "advisories": self.advisories,
                "review_required": self.review_required, "advanced": self.advanced,
                "selection": self.selection}


def decide(conn: Any, *, run_id: Optional[str], company: Optional[Company],
           score_row: Optional[dict[str, Any]], qualification: Optional[dict[str, Any]],
           contacts: Iterable[dict[str, Any]], selected: bool = False,
           selection_status: str = "none", selected_tiers: Optional[str] = None) -> Decision:
    """Ready for Outreach in this run, with every reason if not.

    ``selected`` says the run's Top-N selection (see ``advancement``) includes
    this company. A selected company that is still a candidate (``advances``) is
    ready: the checks that would have held it are returned as ``advisories``. A
    missing contact is one of those notes (``no_contact_email``), never a reason to
    hold: the company goes to Outreach and waits there in Manual Review until a
    person adds a contact. Anyone else, whatever their tier, needs every other
    check to pass."""
    found = _readiness_reasons(conn, run_id=run_id, company=company, score_row=score_row,
                               qualification=qualification, contacts=contacts)
    # Advisory-only findings stay visible but never hold anyone.
    notes = [r for r in found if r["code"] in NOTE_ONLY_CODES]
    reasons = [r for r in found if r["code"] not in NOTE_ONLY_CODES]
    if selection_status == "unreadable":
        # Neither "selected" nor "not selected" is known, so nothing is released and the
        # page says why, instead of showing the readiness checks as if the run had no selection.
        return Decision(False, [_reason("selection_unreadable",
                                        "the run's recorded Top-N selection could not be read, so whether "
                                        "this company advances is unknown; try again"), *reasons],
                        notes, selection="unreadable")
    # A recorded selection lifts Tier A/B, and Tier C only when the run recorded it in the "ABC" mode.
    if selected and advances(score_row, SELECTABLE_TIERS if selected_tiers == "ABC" else ADVANCING_TIERS):
        return Decision(True, [], found, advanced=True, selection="recorded")
    return Decision(not reasons, reasons, notes, selection=selection_status)


def _readiness_reasons(conn: Any, *, run_id: Optional[str], company: Optional[Company],
                       score_row: Optional[dict[str, Any]], qualification: Optional[dict[str, Any]],
                       contacts: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    reasons = []
    if not recipients.has_usable(contacts):
        reasons.append(_reason(NEEDS_CONTACT_CODE, "no contact with a usable email address yet (a person can add one in Outreach)"))
    if score_row is None:
        reasons.append(_reason("not_scored_in_run",
                               "this run did not score the company (a matched company is not "
                               "handed over again)"))
    elif score_row.get("disqualified") or (score_row.get("metrics") or {}).get("disqualified"):
        reasons.append(_reason("disqualified", "the company is disqualified"))
    if qualification is None:
        reasons.append(_reason("not_qualified_in_run", "the company is not qualified in this run"))
    if company is None:
        reasons.append(_reason("company_missing", "no stored company record"))
    else:
        reasons += hold_reasons(conn, company, score_row, run_id)
    return reasons


# --- releasing contacts ---------------------------------------------------------
# Seeing a contact (a person reviewing in the Dashboard) and releasing one to
# Outreach are separate. The hand-off responses carry addresses only for a
# company that is ready; review has a route of its own.

WITHHELD = "[withheld: company held for review]"


@dataclass(frozen=True)
class Release:
    decision: Decision
    contacts: list[dict[str, Any]]     # what a hand-off artifact may carry
    blocked: Optional[dict[str, Any]]  # set when stored contacts are being withheld


def release(conn: Any, *, run_id: Optional[str], company: Optional[Company],
            score_row: Optional[dict[str, Any]], qualification: Optional[dict[str, Any]],
            contacts: Iterable[dict[str, Any]],
            lineage_row: Optional[dict[str, Any]] = None, selected: bool = False,
            selection_status: str = "none", selected_tiers: Optional[str] = None) -> Release:
    """Decide readiness and which contacts leave with it: all of them for a
    ready company, none otherwise. ``lineage_row`` is the company's latest
    score, which decides lineage for a run that has no score of its own."""
    contacts = list(contacts)
    decision = decide(conn, run_id=run_id, company=company, score_row=score_row,
                      qualification=qualification, contacts=contacts, selected=selected,
                      selection_status=selection_status, selected_tiers=selected_tiers)
    unrecorded = bool(contacts) and snapshots.lineage_missing(score_row or lineage_row)
    if unrecorded and not any(r["code"] == "score_lineage_missing" for r in decision.reasons):
        decision = Decision(False, [_reason("score_lineage_missing",
                                            "the score's input snapshot was not recorded"),
                                    *decision.reasons], decision.advisories,
                    selection=decision.selection)
    if decision.ready or not contacts:
        return Release(decision, contacts if decision.ready else [], None)
    codes = [r["code"] for r in decision.reasons]
    return Release(decision, [], {
        "reason": "score_lineage_missing" if unrecorded else codes[0], "reasons": codes,
        "contacts_withheld": len(contacts)})


def redact_addresses(payload: Any, addresses: Iterable[str]) -> Any:
    """Remove the given contact addresses wherever else a response repeats them
    (assessment decision makers, evidence text)."""
    wanted = sorted({a.strip() for a in addresses if a and a.strip()}, key=len, reverse=True)
    if not wanted:
        return payload
    pattern = re.compile("|".join(map(re.escape, wanted)), re.I)

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            return pattern.sub(WITHHELD, node)
        if isinstance(node, dict):
            return {walk(k): (None if k == "hunter_email" else walk(v)) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(v) for v in node]
        return node

    return walk(payload)
