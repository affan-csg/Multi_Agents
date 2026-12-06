"""Build research quality reports (Phase 0, read-only).

Reads a snapshot written by export_quality_fixtures.py -- or, with --live, does
the same GET-only export in memory -- and writes one JSON report and one
markdown summary per run. Nothing is written to the database and no provider
(Gemini, Hunter) is called.

Usage:
    python scripts/research_quality_report.py --snapshot data/quality_fixtures/production_snapshot_2026-12-05.json --out-dir <dir>
    python scripts/research_quality_report.py --live --out-dir <dir> [--run-id disc-...]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from csg.config import load_config  # noqa: E402
from csg.research_quality import render_markdown, run_quality_report  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--live", action="store_true", help="GET-only export in memory")
    parser.add_argument("--run-id", action="append", help="repeatable; default = every run in the data")
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    if args.live:
        from dotenv import dotenv_values
        from export_quality_fixtures import ReadOnlyPostgrest, export

        env = dotenv_values(ROOT / ".env")
        key = env.get("RESEARCH_SUPABASE_SERVICE_KEY") or env.get("RESEARCH_SUPABASE_KEY")
        bundle = export(ReadOnlyPostgrest(env["RESEARCH_SUPABASE_URL"], key))
    else:
        bundle = json.loads(args.snapshot.read_text(encoding="utf-8"))

    cfg = load_config()
    run_ids = args.run_id or [run["run_id"] for run in bundle.get("runs", [])]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for run_id in run_ids:
        report = run_quality_report(cfg, bundle, run_id)
        (args.out_dir / f"quality_{run_id}.json").write_text(
            json.dumps(report, indent=1, default=str), encoding="utf-8")
        (args.out_dir / f"quality_{run_id}.md").write_text(render_markdown(report), encoding="utf-8")
        print(f"{run_id}: {report['companies']} companies, grades {report['grades']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
