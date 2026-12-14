"""Audit every company with no ATS and no confirmed job signal: why, and what it would take to fix.

READ ONLY. It selects from `companies` and prints; it writes nothing, calls no model, no Hunter and no web
page. Each company lands in one category (csg.source_access.CATEGORIES) with a way forward:

  redetect   the pipeline can fix it by reading the sources again: `csg redetect-ats` (a record from before detection
             kept evidence, a vendor Research can read now, a script-drawn page on a worker with a browser)
  later      a throttle or an outage: a later re-check reads it
  access     needs access Research does not have (a site that refuses us, a page that needs a browser)
  adapter    an unsupported job-board vendor: needs a reader built against a real answer from that vendor
  review     a person decides (an unproven board, a careers page that shows no board or vendor)
  none       working as designed

    python scripts/unknown_ats_audit.py            # a table
    python scripts/unknown_ats_audit.py --json     # the same, as JSON
    python scripts/unknown_ats_audit.py --run RUN  # only companies scored in one run
"""

from __future__ import annotations

import argparse
import json
from collections import Counter

from csg import db, redetect, source_access


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--run", help="only the companies scored in this run")
    args = parser.parse_args()

    conn = db.connect()
    try:
        rows = db.select_all(conn, "companies", key="domain",
                             select="domain,name,ats_provider,hiring_signal,last_checked,research_outcomes")
        if args.run:
            scored = {r["domain"] for r in conn.select("scores", run_id=f"eq.{args.run}", select="domain")}
            rows = [r for r in rows if r["domain"] in scored]
    finally:
        conn.close()

    unknown = redetect.select(rows, redetect.UNCONFIRMED)
    report = []
    for row in sorted(unknown, key=lambda r: r["domain"]):
        found = source_access.audit(row)
        access = source_access.access_status(row.get("research_outcomes"))
        cooling = redetect.cooldown_until(row)
        report.append({"domain": row["domain"], **found,
                       **({"http_status": access["http_status"], "urls": access["urls"],
                           **{k: access[k] for k in ("protection", "retry_after") if access.get(k)}} if access else {}),
                       **({"cooling_down_until": cooling.strftime("%Y-%m-%dT%H:%M:%SZ")} if cooling else {})})

    if args.json:
        print(json.dumps(report, indent=2))
        return
    print(f"{len(unknown)} of {len(rows)} companies have no confirmed job signal\n")
    for category, count in Counter(r["category"] for r in report).most_common():
        summary, fix = source_access.CATEGORIES[category]
        print(f"{count:3}  {category:28} [{fix:9}] {summary}")
    print()
    for item in report:
        where = item.get("url") or item.get("vendor") or item.get("board") or ""
        also = f" (+ {', '.join(item['also'])})" if item["also"] else ""
        print(f"{item['domain']:26} {item['category']:28}{also} {where}")


if __name__ == "__main__":
    main()
