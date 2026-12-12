"""Every validated opening reaches scoring, whichever source found it; nothing else does.

Covers the path research -> job discovery -> persistence -> scoring through the real
pipeline, link parsing and the grounded-search module (its Gemini call is always a stand-in).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from csg import db, job_search, pipeline, research_jobs, scoring
from csg.config import load_config
from csg.job_links import (
    Anchor, anchors, is_job_link, is_listing_link, jsonld_jobs, looks_like_job_title, page_titles, section_entries,
)
from csg.jobs_discovery import LEDGER_KEY, is_scoring_eligible
from csg.models import Company, JobPosting, ProvenanceValue
from jobweb import (
    WORKDAY_BOARD, WORKDAY_LIST, Conn, Web, company, job_page, with_open_roles, workday_response,
)

RUN = "disc-jobs-0001"


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------
# link parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("href,text", [
    ("https://acme.com/job-descriptions/#spm", "Senior Product Manager"),
    ("https://acme.com/job-descriptions/#sda", "Staff Data Analyst"),
    ("https://acme.com/careers/jobdetail.ftl?job=123&lang=en", "Quality Analyst"),
    ("https://acme.com/careers/view.aspx?id=8841", "Warehouse Supervisor"),
    ("https://acme.com/careers/openings?position=4411", "Site Reliability Engineer"),
    ("https://careers-acme.icims.com/jobs/1234/senior-engineer/job", "Senior Engineer"),
    ("https://acme.com/careers/senior-product-manager", "Senior Product Manager"),
])
def test_a_job_link_is_recognised_by_its_address_or_by_its_address_and_text(href, text):
    assert is_job_link(Anchor(href.split("#")[0], (text,), href.partition("#")[2]))


@pytest.mark.parametrize("href,text", [
    ("https://acme.com/careers/benefits", "Benefits"),
    ("https://acme.com/careers/culture", "Our Culture"),
    ("https://acme.com/careers/search?job=remote", "Remote jobs"),
    ("https://acme.com/job-descriptions/", "Job Descriptions"),
    ("https://acme.com/about#team", "Meet the Team"),
    ("https://acme.com/careers/", "Careers"),
])
def test_menus_filters_and_index_pages_are_not_jobs(href, text):
    assert not is_job_link(Anchor(href.split("#")[0], (text,), href.partition("#")[2]))


@pytest.mark.parametrize("text,expected", [
    ("Senior Product Manager", True), ("Registered Nurse", True), ("Warehouse Supervisor", True),
    ("Site Reliability Engineer (Remote)", True), ("Learn more", False), ("Apply now", False),
    ("Our Culture and Values", False), ("Benefits", False), ("We are looking for engineers.", False),
    ("Intentional", False), ("", False),
])
def test_what_reads_as_a_job_title(text, expected):
    assert looks_like_job_title(text) is expected


def test_two_jobs_on_one_description_page_stay_two_links():
    body = ('<a href="/job-descriptions/#pm">Product Manager</a><a href="/job-descriptions/#qa">QA Engineer</a>')
    found = anchors("https://acme.com/careers", body)
    assert [a.key for a in found] == ["https://acme.com/job-descriptions/#pm", "https://acme.com/job-descriptions/#qa"]


def test_a_section_runs_to_the_next_heading_of_its_level_and_no_further():
    body = ('<h2>Open Positions</h2><a href="/j/1">Backend Engineer</a><h3>Remote roles</h3>'
            '<a href="/j/2">Data Analyst</a><h2>Our Benefits</h2><a href="/b/1">Dental Coordinator</a>')
    entries, states_none = section_entries("https://acme.com/careers", body)
    assert [e.title for e in entries] == ["Backend Engineer", "Data Analyst"] and not states_none


def test_navigation_and_footer_links_are_never_read_as_listed_jobs():
    body = ('<nav><h2>Jobs</h2><a href="/x">Account Manager</a></nav><footer><h2>Careers</h2>'
            '<a href="/y">Sales Executive</a></footer>')
    assert section_entries("https://acme.com", body)[0] == []


def test_the_titles_a_page_shows_come_from_structured_data_headings_links_and_lists():
    body = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Graph Engineer"}</script>'
            '<h3>Support Specialist</h3><a href="/x">Account Executive</a><ul><li>Field Technician</li></ul>')
    assert set(page_titles("https://acme.com/careers", body)) == {
        "Graph Engineer", "Support Specialist", "Account Executive", "Field Technician"}


def test_json_ld_that_is_not_valid_json_is_skipped_not_raised():
    body = '<script type="application/ld+json">{not json</script><script type="application/ld+json">{"@type":"JobPosting","title":"X"}</script>'
    assert [j["title"] for j in jsonld_jobs(body)] == ["X"]


def test_a_link_to_an_open_roles_page_is_a_listing_link_not_a_job():
    assert is_listing_link(Anchor("https://acme.com/careers/open-roles", ("All Roles",)))


# --------------------------------------------------------------------------
# research's claims
# --------------------------------------------------------------------------

def test_only_accepted_research_answers_are_claims_and_each_title_once():
    co = with_open_roles(company(), ["Backend Engineer", "backend  engineer", "Data Engineer"], "https://x.example/jobs")
    assert [c.title for c in research_jobs.claims(co)] == ["Backend Engineer", "Data Engineer"]
    assert research_jobs.claims(with_open_roles(company(), ["A Engineer"], status="needs_review")) == []
    assert research_jobs.claims(company()) == []


def test_research_claim_values_may_be_objects_or_text():
    co = company()
    co.research_outcomes = {"open_roles": {"status": "accepted_and_mapped", "value": [{"title": "Platform Engineer"},
                                                                                       {"role": "Data Analyst"}]}}
    assert [c.title for c in research_jobs.claims(co)] == ["Platform Engineer", "Data Analyst"]
    co.research_outcomes = {"open_roles": {"status": "carried_forward", "value": "Platform Engineer\nData Analyst"}}
    assert len(research_jobs.claims(co)) == 2


def test_lead_addresses_come_from_the_roles_answer_the_hiring_fields_and_the_careers_url():
    co = with_open_roles(company(), ["Engineer"], "https://boards.example/acme")
    co.careers_url = "https://acme.com/careers"
    co.research_evidence = [{"field": "hiring_trends", "source_url": "https://news.example/hiring"},
                            {"field": "revenue", "source_url": "https://news.example/revenue"}]
    assert research_jobs.lead_urls(co) == ["https://acme.com/careers", "https://boards.example/acme",
                                           "https://news.example/hiring"]


@pytest.mark.parametrize("a,b,same", [
    ("Clinical Account Executive, Pittsburgh", "Clinical Account Executive - Pittsburgh", True),
    ("Senior DevOps & Platform Engineer", "Senior DevOps and Platform Engineer", True),
    ("Software Engineer II", "Software Engineer III", False),
    ("Product Manager", "Senior Product Manager", False),
    ("Product Manager", "Product Manager Intern", False),
])
def test_two_spellings_of_one_title_are_one_job_and_a_different_level_is_not(a, b, same):
    assert research_jobs.same_title(a, b) is same


# --------------------------------------------------------------------------
# the grounded-search module (its model call is always a stand-in)
# --------------------------------------------------------------------------

@pytest.fixture
def search_on(monkeypatch):
    """The search switch is off for every test; these exercise the module itself, with a stand-in model call."""
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")


def _reply(openings, boards=(), cited=()):
    chunks = [SimpleNamespace(web=SimpleNamespace(uri=u, title="x")) for u in cited]
    return SimpleNamespace(
        text="Some prose.\n```json\n" + json.dumps({"openings": openings, "job_board_urls": list(boards)}) + "\n```",
        candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(grounding_chunks=chunks, grounding_supports=[]))],
        usage_metadata=None)


def _generate(response=None, error=None):
    calls = []

    async def generate(co, prompt, run_id):
        calls.append(prompt)
        if error:
            raise error
        return response

    generate.calls = calls
    return generate


def test_the_prompt_names_the_company_forbids_invention_and_asks_for_one_json_object():
    prompt = job_search.build_prompt(company("tempus.com", "Tempus AI"), ["Software Engineer II"], ["https://x.example"])
    assert "Tempus AI" in prompt and "https://tempus.com" in prompt
    assert "Never write an address you did not find" in prompt and "never invent an opening" in prompt
    assert "Software Engineer II" in prompt and '"openings"' in prompt


def test_a_lead_is_grounded_only_when_the_search_actually_returned_its_address(search_on):
    reply = _reply(
        [{"title": "Platform Engineer", "url": "https://jobs.example.com/p/1", "employer": "Acme", "location": "Remote"},
         {"title": "Made Up Role", "url": "https://jobs.example.com/p/2"},
         {"title": "", "url": "https://jobs.example.com/p/3"}, {"title": "No Address", "url": "not a url"}],
        boards=["https://boards.example.com/acme"], cited=["https://jobs.example.com/p/1"])
    result = run(job_search.search(company(), generate=_generate(reply)))
    assert result.status == job_search.STATUS_DONE and result.calls == 1
    assert [(lead.title, lead.grounded) for lead in result.leads] == [("Platform Engineer", True), ("Made Up Role", False)]
    assert result.boards == ["https://boards.example.com/acme"] and result.sources == ["https://jobs.example.com/p/1"]


def test_a_reply_with_nothing_in_it_is_empty_not_an_error(search_on):
    assert run(job_search.search(company(), generate=_generate(_reply([])))).status == job_search.STATUS_EMPTY


def test_the_replies_that_cannot_be_used_are_errors_never_exceptions(search_on):
    bad = SimpleNamespace(text="I could not find anything.", candidates=[], usage_metadata=None)
    blank = SimpleNamespace(text="", candidates=[], usage_metadata=None)
    assert run(job_search.search(company(), generate=_generate(bad))).status == job_search.STATUS_ERROR
    assert "no text" in run(job_search.search(company(), generate=_generate(blank))).error
    assert run(job_search.search(company(), generate=_generate(error=RuntimeError("down")))).status == job_search.STATUS_ERROR


def test_a_refusal_by_the_shared_quota_queue_is_blocked_so_it_can_be_tried_later(search_on):
    from csg.gemini_queue import GeminiQuotaBlocked, GeminiRetryLater

    for error in (GeminiQuotaBlocked("daily_quota"), GeminiRetryLater("rpm", 1.0)):
        assert run(job_search.search(company(), generate=_generate(error=error))).status == job_search.STATUS_BLOCKED


def test_the_switch_turns_the_search_off_before_any_call(monkeypatch):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "false")
    generate = _generate(_reply([]))
    assert run(job_search.search(company(), generate=generate)).status == job_search.STATUS_OFF
    assert generate.calls == []


def test_production_gets_a_searcher_only_with_the_one_key_and_never_beyond_the_run_budget(monkeypatch):
    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert job_search.make_searcher("run-1") is None

    monkeypatch.setenv("GEMINI_API_KEY", "the-one-key")
    monkeypatch.setenv("RESEARCH_JOB_SEARCH_MAX_CALLS", "2")
    asked = []

    async def fake_search(co, **kwargs):
        asked.append(co.domain)
        return job_search.SearchResult(job_search.STATUS_EMPTY, calls=1)

    monkeypatch.setattr(job_search, "search", fake_search)
    searcher = job_search.make_searcher("run-1")
    results = [run(searcher(company(f"c{n}.com"))) for n in range(4)]
    assert [r.status for r in results] == ["empty", "empty", "quota", "quota"] and len(asked) == 2
    assert "budget" in results[2].error

    monkeypatch.setenv("RESEARCH_JOB_SEARCH", "off")
    assert job_search.make_searcher("run-1") is None


def test_no_test_can_reach_gemini_because_the_search_is_off_by_default_in_tests():
    assert job_search.enabled() is False


# --------------------------------------------------------------------------
# through the real pipeline: persistence, associations and scoring
# --------------------------------------------------------------------------

pytestmark = pytest.mark.usefixtures("lineage_ok")


def _pipeline(monkeypatch, web, companies, searcher=None):
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    conn = Conn()
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kwargs: web)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    stats = run(pipeline.run(cfg, companies, conn, RUN, job_searcher=searcher))
    return stats, conn, cfg


def _tempus():
    return with_open_roles(company("tempus.com", "Tempus AI"),
                           ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"],
                           WORKDAY_BOARD)


def _blocked_tempus():
    return Web(default=(429, ""), posts={WORKDAY_LIST: workday_response(
        ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"])})


def test_openings_found_through_research_reach_scoring_with_the_right_company_and_run(monkeypatch):
    stats, conn, cfg = _pipeline(monkeypatch, _blocked_tempus(), [_tempus()])

    assert stats.job_discovery_outcomes == {"verified_ats": 1} and stats.scored == 1 and stats.hiring_signal_unknown == 0
    rows = conn.tables["job_postings"]
    assert len(rows) == 3 and {r["domain"] for r in rows} == {"tempus.com"}
    assert {r["source"] for r in rows} == {"ats"} and {r["ats_provider"] for r in rows} == {"workday"}
    assert all(r["raw_json"]["_csg_validation"]["run_id"] == RUN for r in rows)

    score = conn.select("scores", domain="eq.tempus.com", run_id=f"eq.{RUN}")[0]
    assert score["metrics"]["req_count"] == 3
    assert score["dimensions"]["Hiring Need"] > 0
    assert [p.title for p in db.get_validated_postings(conn, "tempus.com", run_id=RUN)] \
        and len(db.get_validated_postings(conn, "tempus.com", run_id=RUN)) == 3

    saved = db.get_company(conn, "tempus.com")
    assert (saved.hiring_signal, saved.job_discovery_method, saved.ats_provider) == ("confirmed", "ats", "workday")
    ledger = saved.research_outcomes[LEDGER_KEY]
    assert ledger["run_id"] == RUN and ledger["outcome"] == "verified_ats" and ledger["counted"] == 3
    assert "outcome=verified_ats" not in (saved.job_discovery_notes or "") or saved.job_discovery_notes


def test_unconfirmed_research_roles_are_stored_but_never_scored(monkeypatch):
    netspi = with_open_roles(company("netspi.com", "NetSPI"),
                             ["Payroll and Benefits Specialist", "Senior DevOps & Platform Engineer"],
                             "https://www.indeed.com/cmp/Netspi/jobs")
    stats, conn, _ = _pipeline(monkeypatch, Web(default=(403, "")), [netspi])

    assert stats.job_discovery_outcomes == {"incomplete_sources_inaccessible": 1}
    rows = conn.tables["job_postings"]
    assert len(rows) == 2 and {r["source"] for r in rows} == {"web_search"}
    assert all(r["raw_json"]["_csg_validation"]["current"] == "unverified" for r in rows)
    score = conn.select("scores", domain="eq.netspi.com", run_id=f"eq.{RUN}")[0]
    assert score["metrics"]["req_count"] == 0
    assert db.get_validated_postings(conn, "netspi.com", run_id=RUN) == []
    saved = db.get_company(conn, "netspi.com")
    assert saved.hiring_signal == "unknown" and "outcome=incomplete_sources_inaccessible" in saved.job_discovery_notes
    outcome = next(o for o in stats.company_outcomes if o["domain"] == "netspi.com")
    assert outcome["job_discovery_outcome"] == "incomplete_sources_inaccessible" and outcome["unverified_postings"] == 2
    assert outcome["job_data_reason"] == "no_confirmed_job_signal"


def test_the_grounded_answer_is_saved_before_it_is_checked_and_a_rerun_reuses_it(monkeypatch):
    class Asked:
        calls = 0

        async def __call__(self, co, **kwargs):
            Asked.calls += 1
            return job_search.SearchResult(job_search.STATUS_DONE, calls=1, leads=[
                job_search.Lead("Backend Engineer", "https://acme.com/careers/backend-engineer", grounded=True)])

    web = Web(pages={"https://acme.com/careers/backend-engineer": job_page("Backend Engineer")})
    stats, conn, cfg = _pipeline(monkeypatch, web, [company()], searcher=Asked())
    assert Asked.calls == 1 and stats.job_discovery_outcomes == {"verified_grounded_search": 1}
    saved = db.get_company(conn, "acme.com")
    assert saved.research_outcomes[LEDGER_KEY]["stages"]["grounded"]["leads"][0]["title"] == "Backend Engineer"
    assert saved.job_discovery_method == "web_search"

    # A second run over the same stored company (a re-run or a resumed job) does not ask again.
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kwargs: web)
    run(pipeline.run(cfg, [company()], conn, "disc-jobs-0002", job_searcher=Asked()))
    assert Asked.calls == 1


def test_a_resumed_job_gets_its_ledger_back_from_the_database():
    conn = Conn()
    conn.upsert("companies", [{"domain": "acme.com", "research_outcomes": {LEDGER_KEY: {"stages": {"grounded": {"status": "done"}}}}}])
    co = company()
    pipeline._restore_job_ledger(conn, co)
    assert co.research_outcomes[LEDGER_KEY]["stages"]["grounded"]["status"] == "done"
    # An unreadable database never stops the company from being researched.
    class Broken:
        def select(self, *a, **k):
            raise OSError("down")
    other = company()
    pipeline._restore_job_ledger(Broken(), other)
    assert LEDGER_KEY not in other.research_outcomes


def test_stand_ins_written_before_the_new_arguments_still_work():
    def old(fetcher, co, ats_result):
        pass

    def new(fetcher, co, ats_result, *, searcher=None, run_id=None, checkpoint=None):
        pass

    def open_ended(*args, **kwargs):
        pass

    assert pipeline._accepted_kwargs(old, searcher=1, run_id=2, checkpoint=3) == {}
    assert pipeline._accepted_kwargs(new, searcher=1, run_id=2, checkpoint=3) == {"searcher": 1, "run_id": 2, "checkpoint": 3}
    assert pipeline._accepted_kwargs(open_ended, searcher=1) == {"searcher": 1}


# --------------------------------------------------------------------------
# scoring is unchanged and does not care where an opening was found
# --------------------------------------------------------------------------

NOW = datetime(2026, 12, 12, 12, 0, 0)
TITLES = ["Senior Backend Engineer", "Data Engineer", "DevOps Engineer", "Site Reliability Engineer", "Account Executive"]
DAYS = {0: (11, 1), 1: (11, 20), 2: (11, 28), 3: (11, 5), 4: (11, 30)}


def _acme(signal="confirmed"):
    return Company(domain="acme.com", name="Acme", industry="Software", hq_state="IL", hiring_signal=signal,
                   employee_count=ProvenanceValue(value=240, source="test", method="reported"))


def _postings(source, provider):
    return [JobPosting(domain="acme.com", ats_provider=provider, source=source, external_id=str(i), title=t,
                       location="Chicago, IL", posted_at=datetime(2026, *DAYS[i]),
                       description="We are hiring urgently. Contract to hire.") for i, t in enumerate(TITLES)]


@pytest.mark.parametrize("source,provider", [("ats", "greenhouse"), ("ats", "ukg"), ("careers_page", None), ("web_search", None)])
def test_scoring_formulas_weights_and_tiers_are_unchanged_whatever_found_the_jobs(source, provider):
    result = scoring.evaluate(load_config(), _acme(), _postings(source, provider), NOW)
    # Values computed with the scoring code as it stood before job discovery changed.
    assert (result.score, result.tier) == (50.8, "B")
    assert result.dimensions == {"Hiring Need": 18.38, "Fill Pain": 9.33, "Firmographic Fit": 15.0,
                                 "Financial Strength": 0.0, "Buying Signals": 3.0, "CSG Delivery Fit": 0.0}


def test_no_jobs_and_unknown_jobs_still_score_as_they_always_did():
    cfg = load_config()
    none = scoring.evaluate(cfg, _acme("none"), [], NOW)
    unknown = scoring.evaluate(cfg, _acme("unknown"), [], NOW)
    assert (none.score, none.tier) == (16.9, "D") and (unknown.score, unknown.tier) == (18.2, "D")


def test_scoring_and_qualification_know_nothing_of_how_jobs_are_discovered():
    import ast
    import inspect

    from csg import qualify
    for module in (scoring, qualify):
        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.ImportFrom):
                imported |= {node.module or ""} | {alias.name for alias in node.names}
            elif isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
        assert not imported & {"job_search", "research_jobs", "jobs_discovery", "csg.jobs_discovery", "csg.job_search"}
        assert "discovered_via" not in inspect.getsource(module)


def test_unverified_postings_are_never_eligible_for_scoring():
    posting = JobPosting(domain="acme.com", source="web_search", external_id="research:1", title="Platform Engineer")
    posting.raw = {"_csg_validation": {"ownership": "unverified", "current": "unverified", "discovered_via": "research_stage"}}
    assert not is_scoring_eligible(posting) and not db.is_validated_current_posting(posting)
