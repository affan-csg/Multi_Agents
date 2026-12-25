"""Phase C pipeline-robustness regressions.

Two production bugs surfaced in the 2026-12-24 audit, both of which crashed a
company's research (recorded as a disqualification in ``dq_reason``) rather than
degrading gracefully:

1. A Supabase 500 ``ON CONFLICT DO UPDATE command cannot affect row a second
   time`` on the ``job_postings`` upsert, when one batch carried two rows with
   the same ``(domain, ats_provider, external_id)`` -- the coarse DB primary
   key, which two genuinely distinct openings can share when both lack an
   external_id (e.g. grounded-search leads with ``external_id=""``).
2. A ``ValueError: Invalid IPv6 URL`` from ``urlparse`` on a malformed scraped
   href, propagating because it is not an ``httpx.HTTPError``.
"""

from __future__ import annotations

from typing import Any

import pytest

from csg import db
from csg.http import safe_host, safe_urlparse
from csg.job_links import anchors as extract_anchors, is_job_link, is_listing_link
from csg.models import JobPosting
from csg.posting_validation import identity_key


# --- Bug 1: job_postings ON CONFLICT batch dedupe -------------------------


class StrictPostgrest:
    """A fake that fails a batch exactly as PostgREST does: a single upsert
    request may not present the same conflict key twice."""

    CONFLICT_KEY = ("domain", "ats_provider", "external_id")

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}

    def upsert(self, table: str, rows: list[dict[str, Any]], on_conflict: str = "") -> None:
        if table == "job_postings":
            seen = set()
            for row in rows:
                k = tuple(row.get(c) for c in self.CONFLICT_KEY)
                if k in seen:
                    raise RuntimeError(
                        "500: ON CONFLICT DO UPDATE command cannot affect row a second time"
                    )
                seen.add(k)
        store = self.tables.setdefault(table, [])
        for row in rows:
            k = tuple(row.get(c) for c in self.CONFLICT_KEY)
            for i, existing in enumerate(store):
                if tuple(existing.get(c) for c in self.CONFLICT_KEY) == k:
                    store[i] = dict(row)
                    break
            else:
                store.append(dict(row))

    def select(self, table: str, select: str = "*", **filters: str) -> list[dict[str, Any]]:
        return list(self.tables.get(table, []))


def _posting(external_id: str, source: str, title: str, **kw: Any) -> JobPosting:
    return JobPosting(
        domain="example.com", ats_provider=None, external_id=external_id,
        title=title, source=source, **kw,
    )


def test_two_leads_with_empty_external_id_do_not_crash_the_upsert():
    # Both collapse to the DB key ("example.com", "web_search", "") -- the exact
    # shape that produced the production 500.
    conn = StrictPostgrest()
    postings = [
        _posting("", "web_search", "Senior Backend Engineer"),
        _posting("", "web_search", "Staff Platform Engineer"),
    ]
    written = db.upsert_postings(conn, postings)
    assert written == 1  # collapsed to one row, no exception
    assert len(conn.tables["job_postings"]) == 1


def test_dedupe_keeps_the_richer_row_and_carries_description_forward():
    conn = StrictPostgrest()
    postings = [
        _posting("", "web_search", "Engineer", description="", location=""),
        _posting("", "web_search", "Engineer, Platform",
                 description="Build the platform.", location="Atlanta, GA"),
    ]
    db.upsert_postings(conn, postings)
    [row] = conn.tables["job_postings"]
    assert row["description"] == "Build the platform."
    assert row["location"] == "Atlanta, GA"


def test_distinct_external_ids_are_never_collapsed():
    conn = StrictPostgrest()
    postings = [
        _posting("search:abc", "web_search", "Engineer A"),
        _posting("search:def", "web_search", "Engineer B"),
    ]
    written = db.upsert_postings(conn, postings)
    assert written == 2
    assert len(conn.tables["job_postings"]) == 2


def test_two_titles_that_normalize_to_one_search_id_do_not_crash():
    # research_jobs.external_id is title-derived, so two leads whose titles
    # normalize to the same slug produce the same ("web_search", "search:...")
    # DB key. Before the fix this crashed the batch; now it collapses safely.
    conn = StrictPostgrest()
    postings = [
        _posting("search:senior-engineer", "web_search", "Senior Engineer"),
        _posting("search:senior-engineer", "web_search", "Senior  Engineer"),
    ]
    written = db.upsert_postings(conn, postings)
    assert written == 1
    assert len(conn.tables["job_postings"]) == 1


def test_db_dedupe_is_a_write_guard_not_a_counting_change():
    # The fix lives in db.upsert_postings only. identity_key -- what the
    # pipeline counts openings by -- is untouched: a URL-bearing lead still has
    # its own identity even when another shares its (empty) external_id.
    a = _posting("", "web_search", "Senior Backend Engineer",
                 url="https://example.com/jobs/1")
    b = _posting("", "web_search", "Staff Platform Engineer",
                 url="https://example.com/jobs/2")
    assert identity_key(a) != identity_key(b)


# --- Bug 2: Invalid IPv6 URL from a malformed href ------------------------


@pytest.mark.parametrize("bad", [
    "http://[malformed",
    "https://[::1",
    "http://[not-closed/path",
])
def test_safe_urlparse_never_raises_on_malformed_authority(bad):
    parts = safe_urlparse(bad)       # must not raise
    assert parts is not None
    assert safe_host(bad) == "" or isinstance(safe_host(bad), str)


def test_malformed_anchor_href_does_not_crash_careers_extraction():
    html = (
        '<html><body>'
        '<a href="http://[broken">Careers at us</a>'
        '<a href="/jobs/1234/senior-backend-engineer">Senior Backend Engineer</a>'
        '</body></html>'
    )
    anchors = extract_anchors("https://example.com/careers", html)
    # The good link survives; the malformed one is dropped, not fatal.
    good = [a for a in anchors if "senior-backend-engineer" in a.url]
    assert len(good) == 1
    assert is_job_link(good[0])
    # Reading each anchor's link helpers never raises, even if a bad one slipped through.
    for a in anchors:
        is_job_link(a)
        is_listing_link(a)
