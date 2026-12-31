"""The usage figures of the four services that cost money per request: Gemini, Google Search, Exa and Serper."""

import asyncio
import csv
import io

import httpx
import pytest
from fastapi.testclient import TestClient

from csg import api, db, search_provider, usage_insights, usage_tracker

PER_QUERY = 0.014
_N = iter(range(1, 10_000))


def row(provider="gemini", stage="enrich_search", domain="acme.com", *, run="r1", usd=None, searches=None, ok=True,
        attempt=1, day="2026-12-31", **more):
    return {"id": next(_N), "created_at": f"{day}T10:00:00+00:00", "provider": provider, "agent": "research",
            "stage": stage, "call_kind": "enrich_firmographics" if provider == "gemini" else "web_search",
            "model": "gemini-3.8-flash" if provider == "gemini" else None, "domain": domain, "run_id": run,
            "campaign_id": None, "success": ok, "error_kind": None if ok else "rate_limited", "retry_count": attempt - 1,
            "attempt_no": attempt, "latency_ms": 100, "est_cost_usd": usd, "grounding_requests": searches,
            "prompt_tokens": 1000 if provider == "gemini" else None,
            "completion_tokens": 200 if provider == "gemini" else None,
            "total_tokens": 1500 if provider == "gemini" else None,
            "thinking_tokens": 300 if provider == "gemini" else None, "cached_tokens": None, "tool_tokens": None, **more}


def exa(**kw):
    return row("exa", "research_search", **{"usd": 0.007, **kw})


def serper(**kw):
    return row("serper", "research_search", **{"usd": 0.001, **kw})


@pytest.fixture
def rows():
    return [
        row(usd=0.10, searches=10), row(usd=0.05, attempt=2),                      # a Gemini retry
        exa(), exa(), exa(usd=None, ok=False), exa(attempt=2),                     # one search failed, then answered
        *[serper() for _ in range(5)], serper(domain="beta.com", run="r2", day="2026-12-30"),
        row(usd=0.02, domain="beta.com", run="r2", day="2026-12-30"),
        row("hunter", "domain_search", usd=None), row("tavily", "web_search", usd=None),
    ]


@pytest.fixture
def client(monkeypatch, rows):
    class Conn:
        def close(self):
            pass

    class Fake(Conn):
        def select(self, table, **filters):
            """Just enough PostgREST for the log's filters."""
            assert table == "api_usage"
            found = rows
            for column, wanted in filters.items():
                if column in ("order", "limit", "select", "and"):
                    continue
                op, value = wanted.split(".", 1)
                found = [r for r in found if {
                    "eq": lambda r: str(r.get(column)) == value,
                    "in": lambda r: r.get(column) in value.strip("()").split(","),
                    "gt": lambda r: (r.get(column) or 0) > float(value),
                    "is": lambda r: str(r.get(column)).lower() == value}[op](r)]
            return sorted(found, key=lambda r: -r["id"])[:int(filters["limit"])]

    monkeypatch.setattr(db, "connect", lambda: Fake())
    monkeypatch.setattr(db, "api_usage_all", lambda conn, run_id=None: [
        dict(r) for r in rows if not run_id or r["run_id"] == run_id])
    return TestClient(api.app)


TOTAL = 0.17 + 10 * PER_QUERY + 3 * 0.007 + 6 * 0.001


def test_each_service_has_its_own_figures_and_they_add_up(client):
    got = client.get("/settings/usage").json()
    services = got["services"]
    figures = {name: (s["requests"], s["searches"], s["failures"], s["retry_attempts"], s["cost_usd"])
               for name, s in services.items()}
    assert figures["gemini"] == (3, 0, 0, 1, 0.17)
    assert figures["google_search"] == (1, 10, 0, 0, 0.14)
    assert figures["exa"] == (4, 3, 1, 1, 0.021)
    assert figures["serper"] == (6, 6, 0, 0, 0.006)
    # Gemini + Exa + Serper requests: Google's searches ran inside Gemini's, so they are not counted twice.
    assert figures["total"] == (13, 19, 1, 2, pytest.approx(TOTAL))
    assert services["gemini"]["prompt_tokens"] == services["total"]["prompt_tokens"] == 3000
    assert services["exa"]["total_tokens"] == 0
    assert got["units"]["total_usd"] == pytest.approx(TOTAL)
    assert got["providers"]["exa"]["requests"] == 4 and got["providers"]["exa"]["rate_limited_429"] == 1
    assert [d["est_cost_usd"] for d in got["providers"]["serper"]["daily"]] == [0.001, 0.005]
    assert got["filter_options"]["providers"] == ["gemini", "google_search", "exa", "serper"]
    assert "research_search" in got["filter_options"]["stages"]


def test_cost_per_company_and_per_run_include_the_new_searches(rows):
    units = usage_insights.units(rows, PER_QUERY)
    assert units["researched_companies"] == 2 and units["research_runs"] == 2
    assert units["measured_usd"] == units["run_usd"] == pytest.approx(TOTAL)


def test_a_run_that_researched_nobody_is_not_a_research_run(rows):
    late = row(stage="qualify", run="r3", usd=0.5, call_kind="qualify")
    units = usage_insights.units([*rows, late], PER_QUERY)
    assert units["research_runs"] == 2 and units["run_usd"] == pytest.approx(TOTAL)
    assert units["total_usd"] == pytest.approx(TOTAL + 0.5)


def test_a_partly_recorded_run_stays_out_of_the_run_average(rows):
    old = row(run="r2", domain="old.com", usd=0.3, cost_basis=usage_insights.FROM_TOTALS)
    units = usage_insights.units([*rows, old], PER_QUERY)
    assert units["research_runs"] == 1 and units["run_usd"] == pytest.approx(TOTAL - 0.021)


@pytest.mark.parametrize("by", ["stage", "company", "run", "day", "model", "agent", "campaign", "provider"])
def test_every_grouping_adds_up_to_the_same_total(client, by):
    groups = client.get("/settings/usage", params={"group_by": by}).json()["breakdown"]
    assert sum(g["requests"] for g in groups) == 13
    assert sum(g["exa_searches"] for g in groups) == 3 and sum(g["serper_searches"] for g in groups) == 6
    assert sum(g["est_cost_usd"] for g in groups) == pytest.approx(0.17)     # tokens only
    assert sum(g["est_cost_usd"] + g["grounding_requests"] * PER_QUERY + g["exa_cost_usd"] + g["serper_cost_usd"]
               for g in groups) == pytest.approx(TOTAL)


def test_by_service_splits_google_search_from_gemini(client):
    groups = {g["group"]: g for g in client.get("/settings/usage", params={"group_by": "provider"}).json()["breakdown"]}
    assert set(groups) == {"gemini", "google_search", "exa", "serper"}
    assert groups["gemini"]["grounding_requests"] == 0 and groups["google_search"]["grounding_requests"] == 10
    assert groups["google_search"]["requests"] == 0


def _csv(response):
    return list(csv.DictReader(io.StringIO(response.text.split("\n", 1)[1])))


@pytest.mark.parametrize("provider,count,usd", [
    ("all_services", 13, TOTAL), ("gemini", 3, 0.17 + 0.14), ("google_search", 1, 0.10 + 0.14),
    ("exa", 4, 0.021), ("serper", 6, 0.006)])
def test_the_service_filter_is_the_same_in_the_log_and_both_exports(client, provider, count, usd):
    log = client.get("/settings/usage/log", params={"provider": provider}).json()["rows"]
    detail = _csv(client.get("/settings/usage/export", params={"provider": provider}))
    summary = _csv(client.get("/settings/usage/export", params={"provider": provider, "kind": "summary",
                                                                "group_by": "company"}))
    assert len(log) == len(detail) == sum(int(r["requests"]) for r in summary) == count
    for table in (detail, summary):
        assert sum(float(r["total_cost_usd"] or 0) for r in table) == pytest.approx(usd)
        # The two cost columns add up to the total on every line: nothing is counted twice.
        for r in table:
            assert float(r["est_cost_usd"] or 0) + float(r["search_cost_usd_list_price"] or 0) \
                == pytest.approx(float(r["total_cost_usd"] or 0))


def test_an_exported_search_has_a_search_cost_and_no_token_cost(client):
    found, failed = [next(r for r in _csv(client.get("/settings/usage/export", params={"provider": "exa"}))
                          if r["success"] == ok) for ok in ("True", "False")]
    assert (found["est_cost_usd"], found["search_cost_usd_list_price"], found["searches"]) == ("", "0.007", "1")
    assert (float(failed["total_cost_usd"]), failed["searches"]) == (0.0, "0")


def test_excel_holds_what_the_csv_does(client):
    from openpyxl import load_workbook

    for kind in ("log", "summary"):
        params = {"kind": kind, "provider": "all_services", "group_by": "provider"}
        sheet = load_workbook(io.BytesIO(client.get("/settings/usage/export",
                                                    params={**params, "format": "xlsx"}).content)).active
        lines = list(sheet.iter_rows(min_row=2, values_only=True))
        table = _csv(client.get("/settings/usage/export", params=params))
        assert list(lines[0]) == list(table[0]) and len(lines) - 1 == len(table)
        at = lines[0].index("total_cost_usd")
        assert sum(line[at] for line in lines[1:]) == pytest.approx(TOTAL)


def test_failing_searches_raise_their_own_alert_and_not_geminis():
    rows = [row(usd=0.01) for _ in range(20)] + [serper(ok=i > 10, usd=None) for i in range(30)]
    assert [a["message"] for a in usage_insights.alerts(rows, PER_QUERY)] == ["11 of 30 Serper searches failed (37%)."]


def test_a_companys_searches_count_toward_its_cost_alert():
    rows = [row(usd=1.5), *[row("exa", "research_search", usd=0.3) for _ in range(2)]]
    assert any("acme.com has cost about $2.10" in a["message"] for a in usage_insights.alerts(rows, PER_QUERY))


# --- what a search writes ------------------------------------------------------------------------

@pytest.fixture
def written(monkeypatch):
    kept = []
    monkeypatch.setattr(usage_tracker, "_enqueue", kept.append)
    return kept


async def _search(answers, monkeypatch):
    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(search_provider.asyncio, "sleep", no_wait)
    replies = iter(answers)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: next(replies))) as client:
        return await search_provider._ask(client, "serper", "acme ceo", domain="acme.com", run_id="r1")


GOOD = {"organic": [{"link": "https://acme.com", "title": "Acme", "snippet": "Acme"}], "credits": 1}


def test_searches_inside_a_stage_are_not_retries_of_it(written, monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "k")
    with usage_tracker.operation():
        with usage_tracker.track("gemini", "enrich_firmographics"):
            pass
        for _ in range(3):
            asyncio.run(_search([httpx.Response(200, json=GOOD)], monkeypatch))
        with usage_tracker.track("gemini", "enrich_firmographics"):
            pass
    assert [r["attempt_no"] for r in written] == [1, 1, 1, 1, 2]        # only the stage's own second request
    searches = written[1:4]
    assert len({r["request_id"] for r in searches}) == 3
    assert written[0]["request_id"] == written[4]["request_id"] not in {r["request_id"] for r in searches}
    assert all((r["provider"], r["stage"], r["est_cost_usd"], r["run_id"], r["domain"])
               == ("serper", "research_search", 0.001, "r1", "acme.com") for r in searches)


def test_a_repeated_search_is_one_request_with_one_retry_and_one_price(written, monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "k")
    asyncio.run(_search([httpx.Response(429), httpx.Response(200, json=GOOD)], monkeypatch))
    first, second = written
    assert first["request_id"] == second["request_id"]
    assert [(r["attempt_no"], r["retry_count"], r["success"], r["est_cost_usd"]) for r in written] \
        == [(1, 0, False, None), (2, 1, True, 0.001)]
    assert second["error_details"] == {"retry_reason": "search_retry"}
    service = usage_insights.services(written, PER_QUERY)["serper"]
    assert (service["requests"], service["searches"], service["failures"], service["retry_attempts"],
            service["cost_usd"]) == (2, 1, 1, 1, 0.001)
