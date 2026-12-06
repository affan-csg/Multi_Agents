"""Export a read-only, privacy-scrubbed snapshot of Research data for offline
quality measurement (Phase 0).

* GET requests only -- this script has no code path that writes to Supabase.
* Contacts are scrubbed: names, emails and LinkedIn URLs are replaced; only
  position, seniority, department, source, confidence and verification
  status are kept (those are what the quality report measures).
* Posting ``raw_json`` is trimmed to the validation stamp and the
  status/expiry/date fields the posting-validation rules read.
* Dashboard polling events (``job_status_read``) are dropped.
* The output is scanned for credential-shaped strings before it is written;
  the export aborts if any are found.

Usage:
    python scripts/export_quality_fixtures.py --out data/quality_fixtures/production_snapshot_<date>.json

The export holds production research, so inside this repository it may only be
written under Research_Agent/data/, which git, Docker and gcloud ignore.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
PAGE = 1000

# Fields of raw_json that posting_validation.py / scoring read. Everything else
# (full ATS payloads, duplicated HTML descriptions) is dropped.
_RAW_KEEP = (
    "_csg_validation", "practice_areas",
    "status", "state", "jobStatus", "postingStatus", "employmentStatus",
    "isActive", "active", "is_open", "isOpen", "isListed",
    "validThrough", "expiresAt", "expirationDate", "closedAt", "closed_at",
    "publishedAt", "published_at", "updated_at", "updatedAt", "first_published",
)
_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),            # Google API keys
    re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}"),  # JWTs (service keys)
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)(api[_-]?key|secret|password|token)=[^&\s\"']{8,}"),
)
_DROP_EVENTS = {"job_status_read"}
# Only research-quality-relevant diagnostics are kept in a fixture.
_KEEP_EVENT_PREFIXES = ("gemini_", "provider_call", "enrichment_")
_EMAIL = re.compile(r"(?<![\w.+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class ReadOnlyPostgrest:
    """Minimal GET-only PostgREST client. There is deliberately no method that
    sends anything other than GET."""

    def __init__(self, url: str, key: str) -> None:
        self._url = url.rstrip("/") + "/rest/v1"
        self._headers = {"apikey": key, "Authorization": f"Bearer {key}"}

    def all(self, table: str, **params: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = httpx.get(
                f"{self._url}/{table}", headers=self._headers,
                params={"select": "*", **params, "limit": str(PAGE), "offset": str(offset)},
                timeout=60,
            )
            if response.status_code == 404 or (
                response.status_code == 400 and "does not exist" in response.text
            ):
                return []  # table absent in this project
            response.raise_for_status()
            page = response.json()
            rows.extend(page)
            if len(page) < PAGE:
                return rows
            offset += PAGE


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def scrub_contact(row: dict[str, Any], index: int) -> dict[str, Any]:
    domain = row.get("domain") or "unknown"
    email = row.get("email") or ""
    return {
        "domain": domain,
        "contact_ref": f"contact-{_digest(email or str(index))}",
        "first_name": "REDACTED",
        "last_name": "REDACTED",
        "email": f"redacted-{_digest(email or str(index))}@{domain}" if email else None,
        "linkedin_url_present": bool(row.get("linkedin_url")),
        "position": row.get("position"),
        "seniority": row.get("seniority"),
        "department": row.get("department"),
        "confidence": row.get("confidence"),
        "verification": row.get("verification"),
        "source": row.get("source"),
        "found_at": row.get("found_at"),
    }


def scrub_decision_maker(person: dict[str, Any]) -> dict[str, Any]:
    """Hunter-sourced people are private individuals: keep the title,
    persona and validation states the report measures, drop identity."""
    out = dict(person)
    out["name"] = "REDACTED" if person.get("name") else None
    if person.get("hunter_email"):
        out["hunter_email"] = f"redacted-{_digest(person['hunter_email'])}@redacted"
    return out


def scrub_emails(text: str) -> str:
    """Replace any remaining address that the targeted scrubbing missed."""
    def _sub(match: re.Match[str]) -> str:
        if match.group(1).startswith("redacted-"):
            return match.group(0)
        return f"redacted-{_digest(match.group(0))}@{match.group(2)}"
    return _EMAIL.sub(_sub, text)


def trim_posting(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("raw_json") or {}
    trimmed = {key: raw[key] for key in _RAW_KEEP if key in raw}
    return {**{k: v for k, v in row.items() if k != "raw_json"}, "raw_json": trimmed}


def scan_for_secrets(text: str) -> list[str]:
    return [pattern.pattern for pattern in _SECRET_PATTERNS if pattern.search(text)]


def export(client: ReadOnlyPostgrest) -> dict[str, Any]:
    runs = client.all("runs", order="started_at.asc")
    run_ids = {run.get("run_id") for run in runs}
    events = [
        event for event in client.all("research_diagnostic_events", order="created_at.asc")
        if event.get("event") not in _DROP_EVENTS
        and event.get("run_id") in run_ids
        and str(event.get("event") or "").startswith(_KEEP_EVENT_PREFIXES)
    ]
    assessments = client.all("company_research_assessments", order="assessed_at.asc")
    for assessment in assessments:
        assessment["decision_makers"] = [
            scrub_decision_maker(person) for person in assessment.get("decision_makers") or []
        ]
    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "export_notes": [
            "read-only GET export; contacts scrubbed; posting raw_json trimmed",
            "decision-maker names/emails scrubbed; any other email address redacted",
            "api_usage and diagnostic events limited to the exported runs;"
            " diagnostics limited to gemini_*/provider_call/enrichment_* events",
        ],
        "runs": runs,
        "companies": client.all("companies", order="domain.asc"),
        "job_postings": [trim_posting(r) for r in client.all("job_postings", order="domain.asc")],
        "scores": client.all("scores", order="scored_at.asc"),
        "qualifications": client.all("qualifications"),
        "qualification_attempts": client.all("qualification_attempts"),
        "contacts": [scrub_contact(r, i) for i, r in enumerate(client.all("contacts"))],
        "assessments": assessments,
        "company_evidence": client.all("company_evidence"),
        "run_company_matches": client.all("run_company_matches"),
        "discovery_sources": client.all("discovery_sources"),
        "api_usage": [
            row for row in client.all("api_usage", order="created_at.asc")
            if row.get("run_id") in run_ids
        ],
        "diagnostic_events": events,
    }


def is_safe_output(path: Path, repo: Path = ROOT.parent, local: Path = ROOT / "data") -> bool:
    """Outside the repository, or under the ignored local data directory."""
    resolved = path.resolve()
    return not resolved.is_relative_to(repo.resolve()) or resolved.is_relative_to(local.resolve())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--env", default=str(ROOT / ".env"))
    args = parser.parse_args(argv)
    if not is_safe_output(args.out):
        print("refusing to write production data inside the repository outside Research_Agent/data/",
              file=sys.stderr)
        return 2

    env = dotenv_values(args.env)
    url = env.get("RESEARCH_SUPABASE_URL")
    key = env.get("RESEARCH_SUPABASE_SERVICE_KEY") or env.get("RESEARCH_SUPABASE_KEY")
    if not url or not key:
        print("RESEARCH_SUPABASE_URL / service key not configured", file=sys.stderr)
        return 2

    bundle = export(ReadOnlyPostgrest(url, key))
    text = scrub_emails(json.dumps(bundle, indent=1, default=str, sort_keys=True))
    if key in text or scan_for_secrets(text):
        print("refusing to write: credential-shaped content found in export", file=sys.stderr)
        return 3
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    counts = {k: len(v) for k, v in bundle.items() if isinstance(v, list)}
    print(json.dumps({"out": str(args.out), "bytes": len(text), "counts": counts}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
