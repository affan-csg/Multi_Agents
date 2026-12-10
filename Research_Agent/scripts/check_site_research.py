"""Run website research and job-board discovery for a list of companies.

HTTP to public pages only: no model call, no database, no contacts. Each run
uses its own empty HTTP cache, so two versions of the code are compared on
what each one fetches.

    python scripts/check_site_research.py --out result.json "Acme=acme.com" ...
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time

# No credential may reach this run, and the cache starts empty. Set before csg
# is imported, and .env does not override variables that already exist.
for _name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "RESEARCH_SUPABASE_URL",
              "RESEARCH_SUPABASE_SERVICE_KEY", "RESEARCH_SUPABASE_SERVICE_ROLE_KEY",
              "HUNTER_API_KEY", "TAVILY_API_KEY", "GROQ_API_KEY", "OUTREACH_API_BASE"):
    os.environ[_name] = ""
os.environ["CSG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="csg_site_check_")

from csg import ats  # noqa: E402
from csg.discovery import site_profile  # noqa: E402
from csg.http import Fetcher  # noqa: E402
from csg.jobs_discovery import discover_jobs  # noqa: E402
from csg.models import Company  # noqa: E402
from csg.posting_validation import is_current_validated_posting  # noqa: E402

USER_AGENT = "CSGResearchBot/1.0 (company research; contact: research@csg.example)"
_FIELDS = ("official_website", "description", "headquarters", "leadership", "services",
           "legal_name", "trading_name", "founded_year", "parent_company", "locations",
           "products", "customers", "linkedin_url", "github_url", "pricing_url")


async def check(name: str, domain: str) -> dict:
    started = time.monotonic()
    company = Company(domain=domain, name=name)
    row: dict = {"name": name, "domain": domain}
    read = await site_profile.read_site(company)
    meta = await site_profile.profile_official_site(company, site=read)
    meta = meta or {}
    pages = meta.get("pages") or []
    row["site_status"] = meta.get("status")
    row["alias"] = meta.get("alias")
    row["redirects_to"] = meta.get("redirects_to")
    row["pages_read"] = [p["url"] for p in pages if p.get("status") == 200 and not p.get("challenge")]
    row["pages_failed"] = [f"{p.get('status')} {p['url']}" for p in pages
                           if p.get("status") != 200 or p.get("challenge")]
    row["sitemap_urls"] = meta.get("sitemap_url_count")
    facts: dict = {}
    for item in company.research_evidence:
        field = item.get("field")
        if field in _FIELDS and not item.get("informational"):
            claim = item.get("claim") or {}
            facts.setdefault(field, []).append(
                {"value": claim.get(field), "url": item.get("source_url")})
    row["people"] = [{**f["value"], "url": f["url"]} for f in facts.pop("leadership", [])
                     if isinstance(f["value"], dict)]
    row["facts"] = facts
    row["site_careers_url"] = company.careers_url

    async with Fetcher(user_agent=USER_AGENT) as fetcher:
        company.research_outcomes["_site_profile"] = meta
        detect_for = getattr(ats, "detect_for_company", None)
        found = await (detect_for(fetcher, company) if detect_for else
                       ats.detect(fetcher, company.domain, company.name, careers_url=company.careers_url))
        jobs = await discover_jobs(fetcher, company, found)
    row.update({
        "ats": f"{jobs.ats_provider}:{jobs.ats_token}" if jobs.ats_provider else None,
        "ats_detected_by": jobs.ats_detected_by,
        "careers_url": jobs.careers_url,
        "job_method": jobs.method,
        "postings": len(jobs.postings),
        "postings_current": sum(1 for p in jobs.postings if is_current_validated_posting(p)),
        "sample_titles": [p.title for p in jobs.postings[:8]],
        "hiring_signal": jobs.hiring_signal,
        "job_notes": jobs.notes,
        "seconds": round(time.monotonic() - started),
    })
    return row


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("companies", nargs="+", help="Name=domain")
    parser.add_argument("--out", required=True)
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()
    gate = asyncio.Semaphore(args.concurrency)

    async def one(spec: str) -> dict:
        name, domain = spec.split("=", 1)
        async with gate:
            try:
                row = await asyncio.wait_for(check(name, domain), 600)
            except Exception as exc:  # one company must not lose the others
                row = {"name": name, "domain": domain, "error": f"{type(exc).__name__}: {exc}"}
        print(f"done {domain} ({row.get('seconds')}s)", file=sys.stderr, flush=True)
        return row

    rows = await asyncio.gather(*(one(spec) for spec in args.companies))
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(rows, handle, indent=1, ensure_ascii=False, default=str)


if __name__ == "__main__":
    asyncio.run(main())
