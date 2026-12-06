"""One-time current-state baseline snapshots of every stored company.

Each company is recorded exactly as stored at the moment of capture, with
association reason ``backfill`` and no run or job. Nothing is reconstructed:
research that was overwritten before migration 017 is gone, and no snapshot
made here claims to be the state of any research run. No score is copied,
recomputed or attributed.

The only writes are calls to ``record_research_snapshot`` (inserts into the
append-only history tables). No existing table is modified, including the
contact records, which are read only to keep them out of the copies (see
docs/research_snapshots/privacy_rules.md). No provider is called.

    python scripts/backfill_snapshots.py                      # dry run, reads only
    python scripts/backfill_snapshots.py --execute \\
        --expect-companies N --expect-manifest HASH           # values from the dry run

Execution refuses to start if the stored state no longer matches the manifest
that was reviewed, or if a research job is active.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from typing import Any

from csg import db, diagnostics, snapshots

LABEL = {
    "kind": "current_state_baseline",
    "captured_by": "backfill",
    "note": ("State as stored at capture time. Not the state of any research run; "
             "research overwritten earlier is not reconstructed."),
}
VERSION_PREFIX = "current-state-baseline;"
FINISHED_JOB_STATES = ("done", "error", "cancelled")


class ReadOnly:
    """The dry run gets a connection that cannot write."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def select(self, table: str, **params: Any) -> list[dict[str, Any]]:
        return self._conn.select(table, **params)


def active_jobs(conn: Any) -> list[dict[str, Any]]:
    return conn.select("agent_jobs", status=f"not.in.({','.join(FINISHED_JOB_STATES)})",
                       select="job_id,kind,status")


def plan(conn: Any) -> dict[str, Any]:
    """Everything the execution would send, summarised. Reads only."""
    reader = ReadOnly(conn)
    now = db.utcnow()
    companies, identity = [], []
    for company in db.all_companies(reader):
        postings, seen = snapshots.load_postings(reader, company.domain)
        assessment = snapshots.load_assessment(reader, company.domain)
        contacts = snapshots.load_contacts(reader, company.domain)
        # Raises, aborting the whole plan, if contact data would survive.
        built = snapshots.build(company, postings, assessment=assessment, contacts=contacts,
                                as_of=now, last_seen=seen)
        text = json.dumps([built.snapshot, built.postings], default=str)
        research = built.snapshot["company"]
        copied = built.snapshot["assessment"] or {}
        # Excludes anything that depends on the clock, so it only changes when
        # the stored state does.
        identity.append([company.domain, built.snapshot["company"], built.snapshot["assessment"],
                         [[r["posting_version_id"], r["first_seen"]] for r in built.postings]])
        companies.append({
            "domain": company.domain,
            "postings": len(built.postings),
            "current_postings": sum(r["current_validated"] for r in built.postings),
            "assessment": bool(built.snapshot["assessment"]),
            "research_status": built.snapshot["research_status"],
            "company_evidence_records": len(research.get("research_evidence") or []),
            "assessment_evidence_records": len(copied.get("evidence") or []),
            "source_urls": len(built.snapshot["source_urls"]),
            "stored_scores_not_copied": len(reader.select("scores", domain=f"eq.{company.domain}",
                                                          select="run_id")),
            "contact_records_not_copied": len(contacts),
            "decision_makers_removed": built.report["decision_makers_removed"],
            "decision_makers_kept": len(copied.get("decision_makers") or []),
            "person_records_removed": built.report["person_records_removed"],
            "public_executives_retained": built.report["public_executives_retained"],
            "retained_roles": built.report["retained_roles"],
            "emails_removed": text.count(snapshots.EMAIL_REMOVED),
            "phones_removed": text.count(snapshots.PHONE_REMOVED),
            "profile_links_removed": text.count(snapshots.PROFILE_REMOVED),
            "contact_names_removed_from_text": text.count(snapshots.CONTACT_REMOVED),
            "contact_leaks": snapshots.contact_leaks([built.snapshot, built.postings], built.privacy),
            "payload_bytes": len(text.encode("utf-8")),
        })
    manifest = hashlib.sha256(json.dumps(
        [snapshots.PRIVACY_RULES, snapshots.PAYLOAD_SCHEMA_VERSION, identity],
        sort_keys=True, default=str).encode("utf-8")).hexdigest()
    totals = {key: sum(c[key] for c in companies) for key in (
        "current_postings", "company_evidence_records", "assessment_evidence_records",
        "stored_scores_not_copied", "contact_records_not_copied", "decision_makers_removed",
        "decision_makers_kept", "person_records_removed", "public_executives_retained",
        "emails_removed", "phones_removed", "profile_links_removed",
        "contact_names_removed_from_text", "contact_leaks", "payload_bytes")}
    return {
        "privacy_rules": snapshots.PRIVACY_RULES,
        "payload_schema_version": snapshots.PAYLOAD_SCHEMA_VERSION,
        "companies": companies,
        "company_count": len(companies),
        "companies_with_assessment": sum(c["assessment"] for c in companies),
        "posting_links": sum(c["postings"] for c in companies),
        **totals,
        "existing_snapshots": len(reader.select("research_snapshots", select="snapshot_id")),
        "active_jobs": active_jobs(reader),
        "manifest": manifest,
    }


def execute(conn: Any, *, expect_companies: int, expect_manifest: str) -> dict[str, Any]:
    current = plan(conn)
    if current["active_jobs"]:
        raise SystemExit(f"refusing: {len(current['active_jobs'])} research job(s) are not finished")
    if current["company_count"] != expect_companies or current["manifest"] != expect_manifest:
        raise SystemExit(
            "refusing: stored state differs from the reviewed dry run "
            f"(companies {current['company_count']}, manifest {current['manifest']})")
    results, failed = [], []
    for company in db.all_companies(conn):
        try:
            made = snapshots.capture_stored(
                conn, company, reason="backfill", run_id=None, label=LABEL,
                version=VERSION_PREFIX + snapshots.code_version())
        except snapshots.LineageError as exc:
            failed.append({"domain": company.domain, "error": str(exc)})
            continue
        results.append({"domain": company.domain, "snapshot_id": made.snapshot_id,
                        "seq": made.seq, "reused_existing_state": made.reused})
    return {"captured": results, "failed": failed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--expect-companies", type=int)
    parser.add_argument("--expect-manifest")
    args = parser.parse_args()
    conn = db.connect()
    try:
        if not args.execute:
            # A dry run writes nothing at all, diagnostic events included.
            diagnostics._write_event = lambda row: None
            print(json.dumps({"dry_run": True, **plan(conn)}, indent=1))
            return 0
        if args.expect_companies is None or not args.expect_manifest:
            parser.error("--execute requires --expect-companies and --expect-manifest from a dry run")
        report = execute(conn, expect_companies=args.expect_companies,
                         expect_manifest=args.expect_manifest)
        print(json.dumps(report, indent=1))
        return 1 if report["failed"] else 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
