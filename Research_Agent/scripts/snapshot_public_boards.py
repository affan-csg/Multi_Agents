"""Snapshot public job boards / careers pages as offline reference fixtures.

Public, unauthenticated GETs only (the same public endpoints the ATS modules
read). Postings are trimmed to the fields the quality report and the Phase 1
regression tests need: title, department, location, URL, dates and listing
state -- no descriptions are stored. Careers pages are stored as the list of
same-site links (href + anchor text) rather than full HTML.

Usage:
    python scripts/snapshot_public_boards.py --out tests/fixtures/research_quality/public_boards_2026-12-05.json
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

UA = {"User-Agent": "Mozilla/5.0 (compatible; research-quality-fixture/1.0)"}

# (label, kind, url) -- what was checked for each Latest Test company.
TARGETS: list[tuple[str, str, str, str]] = [
    ("scale.com", "workable", "scale", "https://apply.workable.com/api/v1/widget/accounts/scale"),
    ("scale.com", "greenhouse", "scaleai", "https://boards-api.greenhouse.io/v1/boards/scaleai/jobs"),
    ("anyscale.com", "ashby", "anyscale", "https://api.ashbyhq.com/posting-api/job-board/anyscale"),
    ("vanta.com", "ashby", "vanta", "https://api.ashbyhq.com/posting-api/job-board/vanta"),
    ("abnormalsecurity.com", "careers_page", "abnormalsecurity.com/careers", "https://abnormalsecurity.com/careers"),
    ("abnormalsecurity.com", "careers_page", "abnormal.ai/careers/open-roles", "https://abnormal.ai/careers/open-roles"),
]


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            text = re.sub(r"\s+", " ", "".join(self._text)).strip()
            self.links.append({"href": self._href, "text": text[:160]})
            self._href = None


def _trim_greenhouse(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "id": job.get("id"), "title": job.get("title"),
        "location": (job.get("location") or {}).get("name"),
        "updated_at": job.get("updated_at"), "first_published": job.get("first_published"),
        "url": job.get("absolute_url"),
    } for job in data.get("jobs") or []]


def _trim_ashby(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "id": job.get("id"), "title": job.get("title"), "department": job.get("department"),
        "team": job.get("team"), "location": job.get("location"),
        "employment_type": job.get("employmentType"), "is_listed": job.get("isListed"),
        "published_at": job.get("publishedAt"), "url": job.get("jobUrl"),
    } for job in data.get("jobs") or []]


def _trim_workable(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "title": job.get("title"), "department": job.get("department"),
        "published_on": job.get("published_on"), "url": job.get("url"),
    } for job in data.get("jobs") or []]


def snapshot(client: httpx.Client) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for domain, kind, token, url in TARGETS:
        entry: dict[str, Any] = {"domain": domain, "kind": kind, "token": token, "url": url}
        try:
            response = client.get(url, headers=UA, timeout=45, follow_redirects=True)
            entry["status"] = response.status_code
            entry["final_url"] = str(response.url)
            entry["redirect_chain"] = [str(r.url) for r in response.history]
            if kind == "careers_page":
                parser = _Links()
                parser.feed(response.text)
                host = urlparse(str(response.url)).netloc
                links = []
                for link in parser.links:
                    absolute = urljoin(str(response.url), link["href"] or "")
                    if urlparse(absolute).netloc == host:
                        links.append({"url": absolute.split("#", 1)[0], "text": link["text"]})
                unique = list({link["url"]: link for link in links}.values())
                entry["same_site_links"] = unique
                entry["same_site_link_count"] = len(unique)
            else:
                data = response.json() if response.status_code == 200 else {}
                trim = {"greenhouse": _trim_greenhouse, "ashby": _trim_ashby, "workable": _trim_workable}[kind]
                entry["jobs"] = trim(data)
                entry["job_count"] = len(entry["jobs"])
        except Exception as exc:  # recorded, not raised: a snapshot is best-effort
            entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
        out.append(entry)
    return {"captured_at": datetime.now(timezone.utc).isoformat(), "boards": out}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    with httpx.Client() as client:
        data = snapshot(client)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    for board in data["boards"]:
        print(board["domain"], board["kind"], board["token"], board.get("status"),
              board.get("job_count", board.get("same_site_link_count")), board.get("final_url"),
              board.get("error", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
