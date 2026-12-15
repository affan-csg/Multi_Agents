"""Re-detecting the job sources of older companies appends evidence and changes nothing that was stored.

No model, no Hunter, no database server and no company website: the web is a stand-in and the "database"
is a few dicts that remember every write.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone

import pytest

from csg import db, redetect, snapshots, source_access
from csg.models import Company
from jobweb import Web, company

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
GH_JOBS = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
CAREERS = '<a href="https://boards.greenhouse.io/acme">Open roles</a>'


def run(coro):
    return asyncio.run(coro)


class Conn:
    """The two calls re-detection makes, over plain dicts, remembering every write."""

    def __init__(self, rows):
        self.rows = {r["domain"]: r for r in rows}
        self.updates: list[tuple[str, dict, dict]] = []

    def select(self, table, **params):
        assert table == "companies"
        wanted = str(params.get("domain", "")).removeprefix("eq.")
        return [dict(r) for d, r in self.rows.items() if not wanted or d == wanted][: params.get("limit") or None]

    def update(self, table, data, **filters):
        self.updates.append((table, data, filters))
        self.rows[filters["domain"].removeprefix("eq.")].update(data)


def web_with_board():
    return Web(pages={"https://acme.com/careers": (200, CAREERS)},
               jsons={"https://boards-api.greenhouse.io/v1/boards/acme/jobs": (200, {"jobs": []}),
                          GH_JOBS: (200, {"jobs": [
                   {"id": 1, "title": "Staff Engineer", "location": {"name": "Austin, TX"},
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "updated_at": "2026-12-10T10:00:00Z",
                    "content": "<p>Build.</p>"}]}),
                   "https://boards-api.greenhouse.io/v1/boards/acme": (200, {"name": "Acme"})})


def stored(domain="acme.com", **extra):
    base = {"domain": domain, "name": "Acme", "first_seen": "2026-12-01T00:00:00+00:00", "research_outcomes": {},
            "last_checked": "2026-12-01T00:00:00+00:00"}
    return {**base, **extra}


# --------------------------------------------------------------------------
# which companies
# --------------------------------------------------------------------------

def test_the_default_scope_is_only_companies_with_no_record_of_what_detection_saw():
    rows = [
        stored("old.com"),                                                                # nothing recorded
        stored("seen.com", research_outcomes={"_ats_detection": {"pages": []}}),          # a run recorded it
        stored("again.com", research_outcomes={db.REDETECTIONS_KEY: {"entries": [{"at": "x"}]}}),      # already re-detected
        stored("signal.com", hiring_signal="confirmed"),
        stored("board.com", ats_provider="lever", hiring_signal="none"),
        stored("empty.com", ats_provider="lever", hiring_signal="unknown"),
    ]
    assert [r["domain"] for r in redetect.select(rows)] == ["old.com", "empty.com"]       # an empty board is no record either
    assert [r["domain"] for r in redetect.select(rows, redetect.UNCONFIRMED)] == [
        "old.com", "seen.com", "again.com", "empty.com"]


# --------------------------------------------------------------------------
# cool-down: a source that refused us is not asked again too soon
# --------------------------------------------------------------------------

def blocked(status=403, at=None, **row):
    host = {"status": status, "skipped": 4, **({"at": at} if at else {})}
    return stored(research_outcomes={"_ats_detection": {"blocked_hosts": {"acme.com": host}}}, **row)


def test_a_host_refused_three_days_ago_is_left_alone_until_the_cooldown_passes():
    row = blocked(403, "2026-12-14T12:00:00Z")
    assert redetect.cooldown_until(row, NOW) == datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)   # 72 h after
    assert redetect.cooldown_until(blocked(403, "2026-12-11T11:00:00Z"), NOW) is None                 # passed
    assert redetect.cooldown_until(blocked(429, "2026-12-15T11:30:00Z"), NOW) == datetime(
        2026, 12, 15, 12, 30, tzinfo=timezone.utc)                                                  # a throttle waits an hour
    assert redetect.cooldown_until(blocked(429, "2026-12-15T10:30:00Z"), NOW) is None


def test_a_record_with_no_time_counts_from_when_the_company_was_last_checked():
    assert redetect.cooldown_until(blocked(403, None, last_checked="2026-12-14T00:00:00+00:00"), NOW) is not None
    assert redetect.cooldown_until(blocked(403, None, last_checked="2026-11-01T00:00:00+00:00"), NOW) is None


def test_an_older_record_that_only_shows_refused_pages_is_cooled_the_same_way():
    pages = [{"step": "careers_scan", "url": "https://acme.com", "status": 403, "bytes": 0},
             {"step": "careers_scan", "url": "https://acme.com/careers", "status": 403, "bytes": 0}]
    row = stored(research_outcomes={"_ats_detection": {"pages": pages}}, last_checked="2026-12-15T06:00:00+00:00")
    assert redetect.cooldown_until(row, NOW) is not None
    assert redetect.cooldown_until(stored(research_outcomes={"_ats_detection": {"pages": [
        {"url": "https://acme.com", "status": 200, "text_chars": 900}]}}), NOW) is None


# --------------------------------------------------------------------------
# one company
# --------------------------------------------------------------------------

def test_a_board_the_companys_page_links_is_found_and_its_openings_are_recorded_with_their_evidence():
    co = company("acme.com", "Acme")
    before = copy.deepcopy(co.model_dump())
    record = run(redetect.redetect(web_with_board(), co, now=NOW))

    assert record["source"] == "redetect" and record["at"] == "2026-12-15T12:00:00Z"
    result = record["result"]
    assert (result["ats_provider"], result["ats_detected_by"], result["verified"]) == ("greenhouse", "careers_page", 1)
    assert result["hiring_signal"] == "confirmed" and result["outcome"] == "verified_ats"
    assert result["postings"] == [{"title": "Staff Engineer", "location": "Austin, TX",
                                   "url": "https://boards.greenhouse.io/acme/jobs/1", "source_label": "Greenhouse",
                                   "url_kind": "job", "external_id": "1", "posted_at": "2026-12-10T10:00:00"}]
    assert record["board_detected"] is True and any(p["url"] == "https://acme.com/careers" for p in record["pages"])
    assert co.model_dump() == before                      # the company given is not changed, not even its outcomes


def test_a_company_whose_pages_are_refused_is_recorded_as_such_and_invents_nothing():
    web = Web(default=(403, "<title>Attention Required! | Cloudflare</title>"))
    record = run(redetect.redetect(web, company("acme.com", "Acme"), now=NOW))
    assert record["board_detected"] is False and record["result"]["verified"] == 0
    assert "postings" not in record["result"] and record["result"]["hiring_signal"] != "none"
    assert record["blocked_hosts"]["acme.com"]["status"] == 403 and record["blocked_hosts"]["acme.com"]["at"].endswith("Z")
    assert any(p.get("protection") == "Cloudflare" for p in record["pages"])
    access = source_access.access_status({db.REDETECTIONS_KEY: {"entries": [record]}})
    assert access["label"] == "Blocked (403)" and access["protection"] == "Cloudflare" and access["retry_after"]


def test_no_search_is_made_re_detection_gives_job_discovery_no_searcher(monkeypatch):
    seen = {}

    async def spy(fetcher, company, ats_result, **kwargs):
        seen.update(kwargs)
        from csg.jobs_discovery import JobDiscoveryResult
        return JobDiscoveryResult()
    monkeypatch.setattr(redetect, "discover_jobs", spy)
    run(redetect.redetect(Web(), company("acme.com", "Acme"), now=NOW))
    assert seen == {}                                       # no searcher, no run id, no checkpoint


# --------------------------------------------------------------------------
# appending
# --------------------------------------------------------------------------

def test_a_result_is_added_beside_what_is_stored_and_nothing_else_is_written():
    detection = {"version": 1, "pages": [{"url": "https://acme.com", "status": 200}]}
    conn = Conn([stored(research_outcomes={"_ats_detection": detection, "_summary": {"x": 1}},
                        ats_provider=None, hiring_signal="unknown")])
    assert redetect.append(conn, "acme.com", {"at": "t1", "result": {}}) == 1
    assert redetect.append(conn, "acme.com", {"at": "t2", "result": {}}) == 2

    [(table, data, filters), (_, data2, _)] = conn.updates
    assert table == "companies" and filters == {"domain": "eq.acme.com"} and set(data) == {"research_outcomes"}
    outcomes = conn.rows["acme.com"]["research_outcomes"]
    assert outcomes["_ats_detection"] == detection and outcomes["_summary"] == {"x": 1}          # untouched
    assert [r["at"] for r in outcomes[db.REDETECTIONS_KEY]["entries"]] == ["t1", "t2"]                       # appended, in order
    assert conn.rows["acme.com"]["hiring_signal"] == "unknown" and conn.rows["acme.com"]["ats_provider"] is None


def test_only_the_newest_results_are_kept_never_a_whole_history_rewritten():
    conn = Conn([stored()])
    for i in range(redetect.MAX_KEPT + 3):
        redetect.append(conn, "acme.com", {"at": f"t{i:02}"})
    kept = [r["at"] for r in conn.rows["acme.com"]["research_outcomes"][db.REDETECTIONS_KEY]["entries"]]
    assert kept == [f"t{i:02}" for i in range(3, redetect.MAX_KEPT + 3)]


def test_a_company_that_is_not_stored_is_not_created():
    with pytest.raises(LookupError):
        redetect.append(Conn([]), "ghost.com", {"at": "t"})


def test_the_snapshot_of_a_company_ignores_what_was_appended():
    base = {"_summary": {"status": "complete"}}
    plain = Company(domain="a.com", name="A", research_outcomes=base)
    again = Company(domain="a.com", name="A", research_outcomes={**base, db.REDETECTIONS_KEY: {"entries": [{"at": "t"}]}})
    as_of = datetime(2026, 12, 14)
    one = snapshots.build(plain, [], assessment=None, contacts=[], as_of=as_of)
    two = snapshots.build(again, [], assessment=None, contacts=[], as_of=as_of)
    assert one.snapshot["content_sha256"] == two.snapshot["content_sha256"]
    assert db.REDETECTIONS_KEY not in two.snapshot["company"]["research_outcomes"]


# --------------------------------------------------------------------------
# the batch
# --------------------------------------------------------------------------

def test_a_dry_run_writes_nothing_and_apply_appends_one_result_per_company():
    rows = [stored("acme.com")]
    conn = Conn(rows)
    db_rows = {"companies": rows}                                      # get_company reads the same dicts

    seen = []
    summary = run(redetect.run(web_with_board(), conn, rows, apply=False, now=NOW, report=seen.append))
    assert [s["state"] for s in summary] == ["found"] and conn.updates == [] and seen == summary

    summary = run(redetect.run(web_with_board(), conn, rows, apply=True, now=NOW))
    assert [s["state"] for s in summary] == ["applied"] and summary[0]["stored"] == 1 and summary[0]["provider"] == "greenhouse"
    assert len(conn.updates) == 1 and conn.rows["acme.com"].get("ats_provider") is None     # evidence only
    assert db_rows


def test_a_company_cooling_down_is_not_asked_and_one_failure_does_not_stop_the_rest():
    cooling = blocked(403, "2026-12-15T09:00:00Z")
    cooling["domain"] = "cool.com"
    rows = [cooling, stored("ghost.com"), stored("acme.com")]
    conn = Conn([cooling, stored("acme.com")])                          # ghost.com is not stored
    web = web_with_board()
    summary = run(redetect.run(web, conn, rows, apply=True, now=NOW))
    by = {s["domain"]: s for s in summary}
    assert by["cool.com"]["state"] == "cooling_down" and by["cool.com"]["retry_after"] == "2026-12-18T09:00:00Z"
    assert by["ghost.com"]["state"] == "failed" and "not a stored company" in by["ghost.com"]["error"]
    assert by["acme.com"]["state"] == "applied"
    assert not any("cool.com" in u for u in web.requested)              # nothing was asked of the cooling company


def test_the_limit_caps_how_many_are_read():
    rows = [stored(f"c{i}.com") for i in range(5)]
    summary = run(redetect.run(Web(), Conn(rows), rows, apply=False, limit=2, now=NOW))
    assert [s["domain"] for s in summary] == ["c0.com", "c1.com"]


# --------------------------------------------------------------------------
# the page reads the newest evidence
# --------------------------------------------------------------------------

def test_the_newest_record_explains_the_company_and_older_ones_are_kept():
    old = {"pages": [{"url": "https://acme.com", "status": 403, "bytes": 0}, {"url": "https://acme.com/careers", "status": 403, "bytes": 0}]}
    newer = {"at": "2026-12-15T12:00:00Z", "pages": [{"url": "https://acme.com/careers", "status": 200, "text_chars": 900}],
             "ats_vendor_hint": {"vendor": "iCIMS", "host": "acme.icims.com", "page": "https://acme.com/careers"}}
    outcomes = {"_ats_detection": old}
    assert source_access.source_status(outcomes)["access"]["label"] == "Blocked (403)"
    outcomes[db.REDETECTIONS_KEY] = {"entries": [newer]}
    status = source_access.source_status(outcomes)
    assert status["access"] is None and status["vendor"]["vendor"] == "iCIMS"
    assert outcomes["_ats_detection"] == old


def test_a_re_check_keeps_why_no_role_was_confirmed_so_it_can_be_explained_on_its_own():
    web = Web(pages={"https://acme.com": (200, '<a href="/careers">Careers</a>'),
                     "https://acme.com/careers": (200, "<h1>Careers</h1><p>Life at Acme.</p>")})
    record = run(redetect.redetect(web, company("acme.com", "Acme"), now=NOW))
    result = record["result"]
    assert "ats_not_detected" in result["causes"] and result["careers_page"]["status"] == "empty"
    reasons = source_access.explain({db.REDETECTIONS_KEY: {"entries": [record]}}, None, result["hiring_signal"])
    assert reasons["jobs"]["code"] != source_access.NOT_DETERMINED
