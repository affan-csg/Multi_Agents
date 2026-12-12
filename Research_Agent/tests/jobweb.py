"""A small fake web for job-discovery tests: pages, JSON, POST APIs and redirects.

No network. A URL nobody registered answers ``default`` (404 unless a test says the
whole site refuses us), so a test states exactly the pages that exist.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from csg.models import Company

UKG_BOARD = "944d4e9c-f503-4e74-bb8b-f79214e2a5e1"
UKG_HOST = "netspi.rec.pro.ukg.net"
UKG_CODE = "NET1500NSPI"
UKG_TOKEN = f"{UKG_HOST}/{UKG_CODE}/{UKG_BOARD}"
UKG_SEARCH = f"https://{UKG_HOST}/{UKG_CODE}/JobBoard/{UKG_BOARD}/JobBoardView/LoadSearchResults"
UKG_LINK = f"https://{UKG_HOST}/{UKG_CODE}/JobBoard/{UKG_BOARD}/?q=&amp;o=postedDateDesc"

WORKDAY_BOARD = "https://tempus.wd5.myworkdayjobs.com/Tempus_Careers"
WORKDAY_TOKEN = "tempus/wd5/Tempus_Careers"
WORKDAY_LIST = "https://tempus.wd5.myworkdayjobs.com/wday/cxs/tempus/Tempus_Careers/jobs"


class Web:
    """Fetcher stand-in. ``pages`` maps url -> (status, body)."""

    def __init__(self, pages: dict[str, tuple[int, str]] | None = None,
                 jsons: dict[str, tuple[int, Any]] | None = None,
                 posts: dict[str, tuple[int, Any] | Callable[[dict], tuple[int, Any]]] | None = None,
                 redirects: dict[str, str] | None = None, default: tuple[int, str] = (404, ""),
                 raise_on: dict[str, BaseException] | None = None):
        self.pages = pages or {}
        self.jsons = jsons or {}
        self.posts = posts or {}
        self.redirects = redirects or {}
        self.default = default
        self.raise_on = raise_on or {}
        self.requested: list[str] = []
        self.stats = {"hits": 0, "misses": 0}

    async def __aenter__(self) -> "Web":
        return self

    async def __aexit__(self, *_args: Any) -> None:
        pass

    async def get_page(self, url: str) -> tuple[int, str, str]:
        self.requested.append(url)
        if url in self.raise_on:
            raise self.raise_on[url]
        status, body = self.pages.get(url, self.default)
        return status, body, self.redirects.get(url, url)

    async def get(self, url: str) -> tuple[int, str]:
        status, body, _ = await self.get_page(url)
        return status, body

    async def get_json(self, url: str) -> tuple[int, Any]:
        self.requested.append(url)
        if url in self.raise_on:
            raise self.raise_on[url]
        if url in self.jsons:
            return self.jsons[url]
        status, body = self.pages.get(url, self.default)
        if status == 200 and body:
            try:
                return status, json.loads(body)
            except ValueError:
                pass
        return status, None

    async def post_json(self, url: str, json_body: dict) -> tuple[int, Any]:
        self.requested.append(url)
        reply = self.posts.get(url)
        if reply is None:
            return self.default[0], None
        return reply(json_body) if callable(reply) else reply


def company(domain: str = "acme.com", name: str = "Acme", **kwargs: Any) -> Company:
    return Company(domain=domain, name=name, **kwargs)


def with_open_roles(co: Company, titles: list[str], source_url: str | None = None,
                    status: str = "accepted_and_mapped", confidence: str = "low") -> Company:
    """Research's answer for a company's open roles, as the research stage stores it."""
    co.research_outcomes = {**co.research_outcomes, "open_roles": {
        "value": titles, "status": status, "source_url": source_url, "confidence": confidence,
        "verification": "gemini_grounded_search", "family": "hiring"}}
    return co


def job_page(title: str) -> tuple[int, str]:
    """A live job page: the title as heading and a way to apply."""
    return 200, f"<html><h1>{title}</h1><p>What you will do.</p><a href='#apply'>Apply Now</a></html>"


def ukg_response(titles: list[str]) -> tuple[int, dict]:
    return 200, {"totalCount": len(titles), "initialTotalOpportunitiesCount": len(titles), "opportunities": [
        {"Id": f"00000000-0000-0000-0000-{i:012d}", "Title": title, "RequisitionNumber": f"R{i}",
         "FullTime": True, "JobCategoryName": "Engineering", "PostedDate": "2026-12-10T10:00:00Z",
         "BriefDescription": f"<p>{title} at NetSPI</p>",
         "Locations": [{"LocalizedName": "Remote - US", "Address": {
             "City": "Minneapolis", "State": {"Code": "MN"}, "Country": {"Name": "United States"}}}]}
        for i, title in enumerate(titles, start=1)]}


def workday_response(titles: list[str]) -> tuple[int, dict]:
    return 200, {"total": len(titles), "jobPostings": [
        {"title": title, "externalPath": f"/job/Chicago/{title.replace(' ', '-')}_R-{i}",
         "locationsText": "Chicago, IL"} for i, title in enumerate(titles, start=1)]}


class Conn:
    """A PostgREST-like in-memory store: enough for pipeline.run and the db helpers it uses."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict]] = {}

    @staticmethod
    def _key(table: str, row: dict) -> tuple:
        if table in {"scores", "qualifications", "qualification_attempts"}:
            return (row.get("domain"), row.get("run_id"))
        if table == "job_postings":
            return (row.get("domain"), row.get("ats_provider"), row.get("external_id"))
        if table == "runs":
            return (row.get("run_id"),)
        return (row.get("domain"),)

    def upsert(self, table: str, rows: list[dict], on_conflict: str = "") -> None:
        store = self.tables.setdefault(table, [])
        for row in rows:
            for index, existing in enumerate(store):
                if self._key(table, existing) == self._key(table, row):
                    store[index] = dict(row)
                    break
            else:
                store.append(dict(row))

    def insert_if_absent(self, table: str, rows: list[dict], on_conflict: str = "") -> list[dict]:
        store = self.tables.setdefault(table, [])
        added = []
        for row in rows:
            if not any(self._key(table, e) == self._key(table, row) for e in store):
                store.append(dict(row))
                added.append(row)
        return added

    def select(self, table: str, select: str = "*", limit: int | None = None, order: str | None = None,
               offset: int | None = None, **filters: str) -> list[dict]:
        rows = list(self.tables.get(table, []))
        for field, expr in filters.items():
            if expr.startswith("eq."):
                rows = [r for r in rows if str(r.get(field)) == expr[3:]]
            elif expr.startswith("in."):
                wanted = set(expr[4:-1].split(","))
                rows = [r for r in rows if str(r.get(field)) in wanted]
        rows = rows[offset or 0:]
        return rows[:limit] if limit else rows

    def update(self, table: str, values: dict, **filters: str) -> None:
        for row in self.select(table, **filters):
            row.update(values)

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass
