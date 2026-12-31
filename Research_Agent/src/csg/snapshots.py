"""Append-only research snapshots and score lineage (migration 017).

A snapshot is what was known about one company at one moment: its research
fields, the latest assessment with evidence, and every posting with all the
fields scoring reads. A score record names the exact snapshot and posting
versions that produced a score.

Policy, in one place:

* a research state or score is never overwritten when it cannot first be (or
  already be) recorded: re-research, re-scoring and rescores stop;
* a company's *first* score for a run is still saved when lineage cannot be
  recorded, so paid research is not discarded, but it is stamped
  ``metrics.lineage.status = "missing"``;
* a score stamped missing is never qualified or handed to Outreach
  (see ``lineage_missing`` and its callers).

Snapshots are permanent, so they carry no contact data (see ``PRIVACY_RULES``
and docs/research_snapshots/privacy_rules.md): nothing sourced from Hunter, no
email addresses, phone numbers or personal profile links in text, and a person
record only for an executive or hiring leader with a role and a public source
URL. The live tables are not changed.

Failures are never swallowed: they raise ``LineageError``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional
from .urls import safe_urlparse as urlparse

from . import db, jobs_first_monitor
from .config import Config
from .diagnostics import log_event, worker_version
from .models import Company, JobPosting, ScoreResult
from .posting_validation import is_current_validated_posting

PAYLOAD_SCHEMA_VERSION = 2
PRIVACY_RULES = "snapshot-privacy-v1"
RECORDED = "recorded"
MISSING = "missing"
EMAIL_REMOVED = "[email removed]"
PHONE_REMOVED = "[phone removed]"
PROFILE_REMOVED = "[profile link removed]"
CONTACT_REMOVED = "[contact removed]"
LABEL_KEY = "_snapshot_label"
PRIVACY_KEY = "_privacy"

# `%40` covers addresses inside encoded mailto links; the look-ahead keeps
# retina image names such as "logo@2x.png" intact.
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+\-]+(?:@|%40)[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*"
    r"\.(?!(?:png|jpe?g|gif|svg|webp)\b)[A-Za-z]{2,}"
)

_PHONE = re.compile(
    r"tel:\+?[0-9][0-9().\- ]{6,}"
    r"|(?<![\w.\-/])(?:\+?1[ .\-])?\(?[2-9]\d{2}\)?[ .\-]\d{3}[ .\-]\d{4}(?![\w\-])"
    r"|(?<!\w)\+\d{1,3}[ .\-]\(?\d{2,4}\)?(?:[ .\-]\d{2,4}){2,3}(?!\d)"
)
_PROFILE = re.compile(r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%\-]+/?", re.I)
# Roles for which a publicly sourced name is worth keeping.
_USEFUL_ROLE = re.compile(
    r"\b(?:chief|c[a-z]{1,2}o|(?:co-?)?founder|president|chair\w*|[se]?vp|vice president|head"
    r"|director|general manager|partner|officer|talent|recruit\w*|people|human resources"
    r"|procurement)\b", re.I)
_PERSON_FIELDS = {"leadership", "founders", "company_leadership"}

_JOB_ID: ContextVar[Optional[str]] = ContextVar("csg_snapshot_job_id", default=None)


class LineageError(RuntimeError):
    """Required lineage could not be established. Nothing was assumed."""


@contextlib.contextmanager
def job_scope(job_id: Optional[str]) -> Iterator[None]:
    """Associate every capture and score made inside with a durable job."""
    token = _JOB_ID.set(job_id)
    try:
        yield
    finally:
        _JOB_ID.reset(token)


def code_version() -> str:
    return worker_version()


# --- privacy (pure) ------------------------------------------------------------

@dataclass(frozen=True)
class Privacy:
    """What one company's Hunter records forbid in its snapshots."""

    names: tuple[str, ...] = ()          # full names not publicly sourced
    emails: frozenset[str] = frozenset()
    profiles: frozenset[str] = frozenset()

    def patterns(self) -> list[re.Pattern[str]]:
        found = [_name_pattern(n) for n in self.names]
        found += [re.compile(re.escape(u) + r"/?(?![A-Za-z0-9_%\-])", re.I) for u in self.profiles]
        return found


NO_PRIVACY = Privacy()


def _name_pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, name.split())) + r"(?!\w)", re.I)


def _full_name(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


def scrub(value: Any, privacy: Privacy = NO_PRIVACY) -> Any:
    """Remove contact details from every string, and NUL bytes JSONB cannot hold.

    A `source_url` keeps a profile link: it is the provenance of a retained
    record. Hunter's own links are removed even there.
    """
    patterns = privacy.patterns()

    def text(item: str, is_source: bool) -> str:
        item = item.replace("\x00", "")
        for pattern in patterns:
            item = pattern.sub(CONTACT_REMOVED, item)
        item = _EMAIL.sub(EMAIL_REMOVED, item)
        item = _PHONE.sub(PHONE_REMOVED, item)
        return item if is_source else _PROFILE.sub(PROFILE_REMOVED, item)

    def walk(node: Any, is_source: bool) -> Any:
        if isinstance(node, str):
            return text(node, is_source)
        if isinstance(node, dict):
            return {walk(k, False): walk(v, k in ("source_url", "source_urls")) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(v, is_source) for v in node]
        return node

    return walk(value, False)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _public_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    host = _host(url)
    return bool(host) and host != "hunter.io" and not host.endswith(".hunter.io")


def _from_hunter(node: dict[str, Any]) -> bool:
    url = node.get("source_url")
    if isinstance(url, str) and (_host(url) == "hunter.io" or _host(url).endswith(".hunter.io")):
        return True
    return any(str(node.get(k) or "").lower() in ("hunter", "hunter.io")
               for k in ("source_type", "source_name"))


@dataclass
class _People:
    kept: list[dict[str, str]] = field(default_factory=list)
    removed: int = 0


_DROP = object()


def _without_bare_names(claim: dict[str, Any], report: _People) -> dict[str, Any]:
    """Drop names listed as plain strings: they carry no role."""
    out = {}
    for key, value in claim.items():
        if isinstance(value, list):
            report.removed += sum(isinstance(v, str) for v in value)
            value = [v for v in value if not isinstance(v, str)]
        out[key] = value
    return out


def _filter_people(node: Any, report: _People, url: Any = None) -> Any:
    """Keep a person record only with a useful role and a public source URL.

    A record is any object with `name` and `title`; its source URL is its own
    or that of the nearest object around it. An evidence entry whose claim is
    removed goes with it, excerpt included.
    """
    if isinstance(node, list):
        kept = (_filter_people(v, report, url) for v in node)
        return [v for v in kept if v is not _DROP]
    if not isinstance(node, dict):
        return node
    if _from_hunter(node):
        report.removed += 1
        return _DROP
    if _public_url(node.get("source_url")):
        url = node["source_url"]
    is_person = "name" in node and "title" in node
    if is_person:
        role, name = str(node.get("title") or ""), _full_name(node.get("name"))
        if not (name and _USEFUL_ROLE.search(role) and _public_url(url)):
            report.removed += 1
            return _DROP
        report.kept.append({"name": name, "role": role, "source_url": url})
    if {str(node.get("field")), str(node.get("criterion"))} & _PERSON_FIELDS:
        claim = node.get("claim")
        # A sentence, or a name without a role, cannot be checked for either.
        if (isinstance(claim, str) and claim.strip()) or (
                isinstance(claim, dict) and "name" in claim and "title" not in claim):
            report.removed += 1
            return _DROP
        if isinstance(claim, dict):
            node = {**node, "claim": _without_bare_names(claim, report)}
    out: dict[str, Any] = {}
    for key, value in node.items():
        result = _filter_people(value, report, url)
        if key == "claim":
            original = node.get("claim")
            emptied = (isinstance(result, dict) and bool(result) and isinstance(original, dict)
                       and all(v == [] for v in result.values()))
            if result is _DROP or emptied:
                return _DROP
        if result is not _DROP:
            out[key] = result
    return out


_DECISION_MAKER_FIELDS = (
    "decision_maker_id", "name", "title", "persona", "evidence_ids",
    "official_site_evidence_ids", "linkedin_evidence_ids",
    "official_site_validation", "linkedin_validation",
)


def _public_decision_makers(
    people: list[dict[str, Any]], evidence: list[dict[str, Any]], hunter_names: set[str],
) -> list[dict[str, Any]]:
    """Only decision makers that did not come from Hunter and that public
    evidence names, with that evidence's URLs."""
    kept = []
    for person in people:
        name = _full_name(person.get("name"))
        if any(str(k).startswith("hunter_") and v for k, v in person.items()) or name in hunter_names:
            continue
        ids = {i for k in ("evidence_ids", "official_site_evidence_ids", "linkedin_evidence_ids")
               for i in (person.get(k) or [])}
        urls = sorted({
            e["source_url"] for e in evidence
            if e.get("evidence_id") in ids and _public_url(e.get("source_url")) and name
            and _name_pattern(name).search(json.dumps([e.get("claim"), e.get("excerpt")], ensure_ascii=False))
        })
        if urls and _USEFUL_ROLE.search(str(person.get("title") or "")):
            kept.append({**{k: person[k] for k in _DECISION_MAKER_FIELDS if k in person},
                         "source_urls": urls})
    return kept


def _hunter_identity(contacts: Iterable[dict[str, Any]],
                     assessment: Optional[dict[str, Any]]) -> tuple[set[str], set[str], set[str]]:
    """Names, emails and profile links of every contact record for a company."""
    names: set[str] = set()
    emails: set[str] = set()
    profiles: set[str] = set()
    for row in contacts:
        first, last = str(row.get("first_name") or "").strip(), str(row.get("last_name") or "").strip()
        if first and last:
            names.add(_full_name(f"{first} {last}"))
        if row.get("email"):
            emails.add(str(row["email"]).strip().lower())
        if row.get("linkedin_url"):
            profiles.add(str(row["linkedin_url"]).strip().rstrip("/").lower())
    for person in (assessment or {}).get("decision_makers") or []:
        if any(str(k).startswith("hunter_") and v for k, v in person.items()):
            if len(_full_name(person.get("name")).split()) > 1:
                names.add(_full_name(person.get("name")))
            if person.get("hunter_email"):
                emails.add(str(person["hunter_email"]).strip().lower())
    return names, emails, profiles


def contact_leaks(payload: Any, privacy: Privacy) -> int:
    """How many contact identifiers still occur in `payload`. Must be zero."""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    lowered = text.lower()
    return (sum(email in lowered for email in privacy.emails)
            + sum(bool(pattern.search(text)) for pattern in privacy.patterns()))


# --- payload building (pure) ---------------------------------------------------

def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _utc(value: Optional[datetime]) -> Optional[str]:
    """Naive datetimes are UTC throughout this code base (see db.utcnow)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def posting_version(posting: JobPosting, privacy: Privacy = NO_PRIVACY) -> dict[str, Any]:
    """The content of one posting, addressed by its hash. Observation times and
    the validation stamp live on the snapshot link, so an unchanged posting is
    stored once."""
    raw = {k: v for k, v in (posting.raw or {}).items()
           if k not in ("_csg_validation", "practice_areas")}
    body = scrub(_jsonable({
        "domain": posting.domain, "source": posting.source,
        "ats_provider": posting.ats_provider, "external_id": posting.external_id,
        "title": posting.title, "department": posting.department,
        "location": posting.location, "employment_type": posting.employment_type,
        "url": posting.url, "posted_at": _utc(posting.posted_at),
        "description": posting.description,
        "listing_state": {
            "raw": raw,
            # Scoring ages a posting from this value as given, offset included.
            "posted_at_as_scored": posting.posted_at.isoformat() if posting.posted_at else None,
        },
    }), privacy)
    return {"posting_version_id": _digest(body), **body}


def _posting_link(posting: JobPosting, as_of: datetime, last_seen: Optional[str],
                  privacy: Privacy) -> dict[str, Any]:
    raw = posting.raw or {}
    return scrub(_jsonable({
        "first_seen": _utc(posting.first_seen),
        "last_seen": last_seen,
        "validation": raw.get("_csg_validation") or {},
        "practice_area": posting.practice_area,
        "practice_areas": list(posting.practice_areas or raw.get("practice_areas") or []),
        "delivery_fit": posting.delivery_fit,
        "current_validated": is_current_validated_posting(posting, as_of),
    }), privacy)


def _source_urls(*trees: Any) -> list[str]:
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("url", "source_url") and isinstance(value, str) and value.startswith("http"):
                    found.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for tree in trees:
        walk(tree)
    return sorted(found)


@dataclass(frozen=True)
class Built:
    snapshot: dict[str, Any]
    postings: list[dict[str, Any]]
    privacy: Privacy
    # What the rules did, for review: counts, and retained roles with sources.
    report: dict[str, Any]


def build(
    company: Company, postings: Iterable[JobPosting], *,
    assessment: Optional[dict[str, Any]], contacts: Iterable[dict[str, Any]], as_of: datetime,
    last_seen: Optional[dict[tuple[str, str], Any]] = None,
    label: Optional[dict[str, Any]] = None,
) -> Built:
    """The exact RPC payload for one company. No I/O.

    `contacts` are the company's stored contact records. They are never copied;
    they say what must not appear. Raises if anything of theirs remains.
    """
    # status/dq_reason are pipeline outcomes and belong to score records.
    payload = _jsonable(company.model_dump(mode="json", exclude={"status", "dq_reason"}))
    # Which runs saved the company is bookkeeping, not research: a snapshot of unchanged research
    # stays the same snapshot whichever run re-entered the company.
    if isinstance(payload.get("research_outcomes"), dict):
        payload["research_outcomes"].pop(db.RUN_CLAIMS_KEY, None)
        payload["research_outcomes"].pop(db.REDETECTIONS_KEY, None)
        payload["research_outcomes"].pop(jobs_first_monitor.KEY, None)
    assessment = _jsonable(assessment) if assessment else None
    names, emails, profiles = _hunter_identity(contacts, assessment)

    people = _People()
    for kind in ("founders", "leadership"):
        outcome = (payload.get("research_outcomes") or {}).get(kind)
        if isinstance(outcome, dict) and isinstance(outcome.get("value"), list):
            outcome["value"] = _without_bare_names({"value": outcome["value"]}, people)["value"]
    payload = _filter_people(payload, people)
    removed_decision_makers = 0
    if assessment:
        stored = assessment.pop("decision_makers", None) or []
        assessment = _filter_people(assessment, people)
        assessment["decision_makers"] = _public_decision_makers(
            stored, assessment.get("evidence") or [], names)
        removed_decision_makers = len(stored) - len(assessment["decision_makers"])
    public_names = {p["name"] for p in people.kept}
    privacy = Privacy(tuple(sorted(names - public_names)), frozenset(emails), frozenset(profiles))
    payload = scrub(payload, privacy)
    assessment = scrub(assessment, privacy) if assessment else None
    retained = sorted({(p["role"], scrub({"source_url": p["source_url"]}, privacy)["source_url"], p["name"])
                       for p in people.kept})

    rows: dict[str, dict[str, Any]] = {}
    for posting in postings:
        version = posting_version(posting, privacy)
        link = _posting_link(posting, as_of,
                             (last_seen or {}).get((posting.source, posting.external_id)), privacy)
        existing = rows.get(version["posting_version_id"])
        if existing is None:
            rows[version["posting_version_id"]] = {**version, **link}
        else:
            existing["current_validated"] = existing["current_validated"] or link["current_validated"]
    ordered = [rows[key] for key in sorted(rows)]

    content = _digest({
        "privacy_rules": PRIVACY_RULES,
        "company": payload,
        "assessment": assessment,
        "postings": [{
            "posting_version_id": r["posting_version_id"], "first_seen": r["first_seen"],
            "validation": {k: r["validation"].get(k) for k in ("ownership", "current", "active_source")},
            "practice_area": r["practice_area"], "practice_areas": r["practice_areas"],
            "delivery_fit": r["delivery_fit"], "current_validated": r["current_validated"],
        } for r in ordered],
    })

    outcomes = payload.get("research_outcomes") or {}
    summary = outcomes.get("_summary") if isinstance(outcomes.get("_summary"), dict) else {}
    metrics = outcomes.get("_metrics") if isinstance(outcomes.get("_metrics"), dict) else {}
    finished = metrics.get("finished_at")
    parsed = db._parse(finished) if isinstance(finished, str) else None
    note = {
        "rules": PRIVACY_RULES,
        "decision_makers_removed": removed_decision_makers,
        "person_records_removed": people.removed,
        "public_executives_retained": len({name for _, _, name in retained}),
    }
    snapshot = {
        "domain": company.domain,
        "content_sha256": content,
        "payload_schema_version": PAYLOAD_SCHEMA_VERSION,
        # Neither the privacy note nor the label is part of the content hash:
        # they describe the capture, not the state.
        "company": {**payload, PRIVACY_KEY: note, **({LABEL_KEY: label} if label else {})},
        "source_urls": _source_urls(payload, assessment),
        "research_status": summary.get("status"),
        "research_finished_at": finished if parsed else None,
        "assessment_id": (assessment or {}).get("assessment_id"),
        "assessment": assessment,
    }
    if contact_leaks([snapshot, ordered], privacy):
        raise ValueError("contact data would remain in the snapshot")
    report = {**note, "retained_roles": [{"role": r, "source_url": u} for r, u in
                                         sorted({(r, u) for r, u, _ in retained})]}
    return Built(snapshot=snapshot, postings=ordered, privacy=privacy, report=report)


def reconstruct(company_payload: dict[str, Any],
                posting_rows: Iterable[dict[str, Any]]) -> tuple[Company, list[JobPosting]]:
    """Rebuild scoring inputs from stored snapshot rows (version joined to link)."""
    company = Company.model_validate(
        {k: v for k, v in company_payload.items() if k not in (LABEL_KEY, PRIVACY_KEY)})
    postings = []
    for row in posting_rows:
        state = row.get("listing_state") or {}
        raw = dict(state.get("raw") or {})
        if row.get("validation"):
            raw["_csg_validation"] = row["validation"]
        areas = list(row.get("practice_areas") or [])
        if areas:
            raw["practice_areas"] = areas
        postings.append(JobPosting(
            domain=row["domain"], ats_provider=row.get("ats_provider"), source=row["source"],
            external_id=row["external_id"], title=row.get("title") or "",
            location=row.get("location"), department=row.get("department"),
            employment_type=row.get("employment_type"), url=row.get("url"),
            posted_at=state.get("posted_at_as_scored"), first_seen=row.get("first_seen"),
            description=row.get("description") or "", raw=raw,
            delivery_fit=row.get("delivery_fit"), practice_area=row.get("practice_area"),
            practice_areas=areas,
        ))
    return company, postings


# --- reading current state ----------------------------------------------------

def load_contacts(conn: db.SupabaseConn, domain: str) -> list[dict[str, Any]]:
    """Read only. Used to know what a snapshot must not contain."""
    return conn.select("contacts", domain=f"eq.{domain}",
                       select="email,first_name,last_name,linkedin_url,source")

def load_assessment(conn: db.SupabaseConn, domain: str) -> Optional[dict[str, Any]]:
    """Latest stored assessment with its evidence, as raw rows."""
    rows = conn.select("company_research_assessments", domain=f"eq.{domain}",
                       order="assessment_version.desc", limit=1)
    if not rows:
        return None
    evidence = conn.select("company_evidence", assessment_id=f"eq.{rows[0]['assessment_id']}",
                           order="evidence_id.asc")
    return {**rows[0], "evidence": evidence}


def load_postings(conn: db.SupabaseConn,
                  domain: str) -> tuple[list[JobPosting], dict[tuple[str, str], Any]]:
    rows = db.select_postings(conn, domain=f"eq.{domain}")
    postings = [db._row_to_posting(r) for r in rows]
    seen = {(p.source, p.external_id): r.get("last_seen") for p, r in zip(postings, rows)}
    return postings, seen


# --- capture ------------------------------------------------------------------

@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    seq: int
    reused: bool
    privacy: Privacy = NO_PRIVACY    # so score inputs address the same versions


def capture(
    conn: db.SupabaseConn, company: Company, postings: Iterable[JobPosting], *,
    reason: str, run_id: Optional[str] = None, as_of: Optional[datetime] = None,
    last_seen: Optional[dict[tuple[str, str], Any]] = None,
    label: Optional[dict[str, Any]] = None, version: Optional[str] = None,
    attempts: int = 2,
) -> Snapshot:
    """Record a snapshot (or, if nothing changed, only the association).

    The database function is idempotent for one (snapshot, reason, run, job),
    so retrying after a lost response is safe.
    """
    try:
        # If the contact records cannot be read, nothing may be captured.
        built = build(company, postings, assessment=load_assessment(conn, company.domain),
                      contacts=load_contacts(conn, company.domain),
                      as_of=as_of or db.utcnow(), last_seen=last_seen, label=label)
        request = {
            "p_snapshot": built.snapshot,
            "p_postings": built.postings,
            "p_association": {"reason": reason, "run_id": run_id, "job_id": _JOB_ID.get(),
                              "code_version": version or code_version()},
        }
    except Exception as exc:
        raise _failed(company.domain, reason, run_id, exc) from exc

    last: Optional[Exception] = None
    for _ in range(max(1, attempts)):
        try:
            result = conn.rpc("record_research_snapshot", request)
            return Snapshot(str(result["snapshot_id"]), int(result["snapshot_seq"]),
                            bool(result["reused"]), built.privacy)
        except Exception as exc:
            last = exc
    raise _failed(company.domain, reason, run_id, last) from last


def capture_stored(
    conn: db.SupabaseConn, company: Company, *, reason: str,
    run_id: Optional[str] = None, as_of: Optional[datetime] = None, **kwargs: Any,
) -> Snapshot:
    """Snapshot `company` together with every posting currently stored for it."""
    try:
        postings, seen = load_postings(conn, company.domain)
    except Exception as exc:
        raise _failed(company.domain, reason, run_id, exc) from exc
    return capture(conn, company, postings, reason=reason, run_id=run_id, as_of=as_of,
                   last_seen=seen, **kwargs)


def _failed(domain: str, reason: str, run_id: Optional[str], exc: object) -> LineageError:
    detail = str(scrub(f"{type(exc).__name__}: {exc}"))[:300]
    log_event("research_lineage_failed", domain=domain, run_id=run_id, stage=reason, error=detail)
    return LineageError(f"{reason} lineage for {domain} could not be recorded ({detail})")


# --- score lineage ------------------------------------------------------------

def scoring_config(cfg: Config) -> tuple[str, dict[str, Any]]:
    raw = scrub(_jsonable(cfg.raw))
    return _digest(raw), raw


def record_score(
    conn: db.SupabaseConn, run_id: str, result: ScoreResult, snapshot: Snapshot,
    scored_postings: Iterable[JobPosting], cfg: Config, *, as_of: datetime, kind: str,
    baseline_run_id: Optional[str] = None,
) -> None:
    """Atomically write the score row, its ledger record and exact inputs.

    On success `result.metrics["lineage"]` says so; on failure it is removed
    and LineageError is raised, with nothing written.
    """
    scored_at = _utc(db.utcnow())
    result.metrics["lineage"] = {"status": RECORDED, "snapshot_id": snapshot.snapshot_id}
    try:
        config_hash, config = scoring_config(cfg)
        conn.rpc("record_research_score", {
            "p_record": {
                "domain": result.domain, "score_run_id": run_id, "kind": kind,
                "snapshot_id": snapshot.snapshot_id, "baseline_run_id": baseline_run_id,
                "job_id": _JOB_ID.get(), "as_of": _utc(as_of),
                "scoring_config_sha256": config_hash, "scoring_config": config,
                "code_version": code_version(), "score": result.score, "tier": result.tier,
                "disqualified": result.disqualified, "dq_reason": result.dq_reason,
                "dimensions": _jsonable(result.dimensions),
                "explanation": [str(r) for r in result.reasons],
                "metrics": _jsonable(result.metrics), "scored_at": scored_at,
            },
            "p_posting_version_ids": [posting_version(p, snapshot.privacy)["posting_version_id"]
                                      for p in scored_postings],
        })
    except Exception as exc:
        # The function is not idempotent: before reporting failure, check that
        # it did not commit and merely lose its response.
        if _was_recorded(conn, result.domain, run_id, scored_at):
            return
        result.metrics.pop("lineage", None)
        raise _failed(result.domain, "score", run_id, exc) from exc


def _was_recorded(conn: db.SupabaseConn, domain: str, run_id: str, scored_at: Optional[str]) -> bool:
    try:
        return bool(conn.select(
            "research_score_records", domain=f"eq.{domain}", score_run_id=f"eq.{run_id}",
            scored_at=f"eq.{scored_at}", select="score_record_id", limit=1))
    except Exception:
        return False


def score_exists(conn: db.SupabaseConn, domain: str, run_id: str) -> bool:
    return bool(conn.select("scores", domain=f"eq.{domain}", run_id=f"eq.{run_id}",
                            select="domain", limit=1))


def save_pipeline_score(
    conn: db.SupabaseConn, run_id: str, result: ScoreResult, snapshot: Optional[Snapshot],
    scored_postings: Iterable[JobPosting], cfg: Config, *, as_of: datetime,
    capture_error: Optional[str] = None,
) -> str:
    """Save a discovery/resume score. Returns RECORDED or MISSING.

    Raises LineageError, writing nothing, when lineage is unavailable and a
    score already exists for this company in this run: replacing it would lose
    it.
    """
    if snapshot is not None:
        kind = "resume" if score_exists(conn, result.domain, run_id) else "discovery"
        try:
            record_score(conn, run_id, result, snapshot, scored_postings, cfg, as_of=as_of, kind=kind)
            return RECORDED
        except LineageError as exc:
            capture_error = str(exc)
    if score_exists(conn, result.domain, run_id):
        raise LineageError(
            f"lineage unavailable for {result.domain}; the score already stored for run {run_id} was kept"
        )
    result.metrics["lineage"] = {"status": MISSING, "reason": (capture_error or "unknown")[:300]}
    db.save_score(conn, run_id, result)
    return MISSING


def lineage_missing(score_row: Optional[dict[str, Any]]) -> bool:
    """True when this score must not be qualified or handed to Outreach.

    Scores written before lineage existed carry no marker and are not affected.
    """
    metrics = (score_row or {}).get("metrics") or {}
    lineage = metrics.get("lineage") if isinstance(metrics, dict) else None
    return isinstance(lineage, dict) and lineage.get("status") == MISSING
