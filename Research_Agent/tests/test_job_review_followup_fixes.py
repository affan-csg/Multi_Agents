"""Regression tests for the second independent review of job discovery (R2-R5).

R2  A Workday/UKG tenant is the company's only when it is called by the company's own
    name: never an acronym, never a shard or a site name on someone else's tenant.
R3  Cited boards are filtered for relevance before the per-company cap is applied.
R4  A board found only by its cited address is looked for again next run, and still has
    to pass every ownership check.
R5  A stored grounded-search answer is reused only for the same company and the same
    prompt, and an empty answer is reused for a shorter time.

(R1, rollback compatibility for UKG/Recruitee/Breezy, is ``test_ats_provider_compatibility.py``.)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from csg import ats, jobs_discovery, job_search
from csg.ats import ukg
from csg.jobs_discovery import LEDGER_KEY, discover_jobs, is_scoring_eligible
from jobweb import Web, company, job_page, ukg_response, with_open_roles, workday_response


def run(coro):
    return asyncio.run(coro)


def counted(result):
    return sorted(p.title for p in result.postings if is_scoring_eligible(p))


def workday(tenant, shard, site, titles):
    return {f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs": workday_response(titles)}


def cited(co, *urls):
    co.research_evidence = [{"field": "hiring_trends", "source_url": url} for url in urls]
    return co


# --------------------------------------------------------------------------
# R2. tenant ownership
# --------------------------------------------------------------------------

def test_an_acronym_of_the_name_is_not_a_tenant_name():
    # "Alpha Systems Global" -> acronym "asg"; a tenant called "asg" is another company.
    co = cited(company("alphasystems.com", "Alpha Systems Global"), "https://asg.wd1.myworkdayjobs.com/Careers")
    assert "asg" in ats._owner_tokens(co.domain, co.name)          # the acronym is still a lead...
    assert not ats.board_is_named_by_token("workday", "asg/wd1/Careers", (co.domain,), co.name)   # ...never an identity
    web = Web(posts=workday("asg", "wd1", "Careers", ["Mainframe Engineer", "COBOL Developer"]))
    assert run(ats.detect_for_company(web, co)) is None


def test_foreign_jobs_from_an_acronym_tenant_never_count_even_if_the_board_was_stored_earlier():
    co = company("alphasystems.com", "Alpha Systems Global")
    web = Web(posts=workday("asg", "wd1", "Careers", ["Mainframe Engineer", "COBOL Developer"]))
    result = run(discover_jobs(web, co, ("workday", "asg/wd1/Careers", ats.CITED_BY, None)))
    assert counted(result) == []
    assert result.hiring_signal != "confirmed"


def test_a_site_name_on_another_companys_tenant_is_not_the_company():
    # The Workday site ("Acme") is not the customer: one tenant can host many sites.
    co = cited(company("acme.com", "Acme"), "https://bigholding.wd3.myworkdayjobs.com/Acme")
    assert not ats.board_is_named_by_token("workday", "bigholding/wd3/Acme", (co.domain,), co.name)
    web = Web(posts=workday("bigholding", "wd3", "Acme", ["Plant Manager"]))
    assert run(ats.detect_for_company(web, co)) is None


def test_a_shard_is_never_compared_with_the_company():
    assert not ats.board_is_named_by_token("workday", "someoneelse/wd1/Careers", ("wd1.com",), "WD1")


@pytest.mark.parametrize("domain,name,token", [
    ("tempus.com", "Tempus AI", "tempus/wd5/Tempus_Careers"),             # the domain's name
    ("example.io", "Tempus AI", "tempusai/wd5/Careers"),                  # the whole normalised name
    ("tempus.com", "Tempus Holdings Inc", "tempus/wd1/External"),         # legal words ignored
])
def test_a_tenant_called_by_the_domain_or_the_full_name_is_still_accepted(domain, name, token):
    tenant, shard, site = token.split("/")
    co = cited(company(domain, name), f"https://{tenant}.{shard}.myworkdayjobs.com/{site}")
    web = Web(posts=workday(tenant, shard, site, ["Data Engineer"]))
    found = run(ats.detect_for_company(web, co))
    assert found and found[:3] == ("workday", token, ats.CITED_BY)


def test_a_company_alias_domain_still_names_the_tenant():
    co = company("tempus.com", "Tempus AI")
    assert ats.board_is_named_by_token("workday", "tempusinc/wd5/Careers", ("tempus.com", "tempusinc.com"), co.name)


def _ukg_web(label, code="ABC1000ALPH"):
    board = "944d4e9c-f503-4e74-bb8b-f79214e2a5e1"
    host = f"{label}.rec.pro.ukg.net"
    search = f"https://{host}/{code}/JobBoard/{board}/JobBoardView/LoadSearchResults"
    return Web(posts={search: ukg_response(["Backend Engineer"])}), f"https://{host}/{code}/JobBoard/{board}/"


def test_a_ukg_acronym_tenant_is_not_the_company_but_its_full_name_is():
    co = company("alphasystems.com", "Alpha Systems Global")
    web, link = _ukg_web("asg")
    assert run(ats.detect_for_company(web, cited(co, link))) is None
    web, link = _ukg_web("alphasystems")
    found = run(ats.detect_for_company(web, cited(company("alphasystems.com", "Alpha Systems Global"), link)))
    assert found and found[0] == "ukg" and found[2] == ats.CITED_BY
    assert ukg.owner_labels(found[1])[0] == "alphasystems"


def test_a_guessed_board_with_an_acronym_name_still_has_to_prove_itself():
    # Not a tenant-assigned vendor: the name alone never counted, and the acronym changes nothing.
    assert not ats.board_is_named_by_token("greenhouse", "asg", ("alphasystems.com",), "Alpha Systems Global")


# --------------------------------------------------------------------------
# R3. relevance before the cap
# --------------------------------------------------------------------------

def _six_competitors():
    return [f"https://boards.greenhouse.io/competitor{n}" for n in range(ats.MAX_LEAD_BOARDS)]


def test_the_real_board_cited_after_six_unrelated_ones_is_still_found():
    co = cited(company("tempus.com", "Tempus AI"), *_six_competitors(),
               "https://tempus.wd5.myworkdayjobs.com/Tempus_Careers")
    web = Web(posts=workday("tempus", "wd5", "Tempus_Careers", ["Data Engineer"]))
    found = run(ats.detect_for_company(web, co))
    assert found and found[:3] == ("workday", "tempus/wd5/Tempus_Careers", ats.CITED_BY)
    # nothing was spent on the competitors' boards
    assert not [url for url in web.requested if "competitor" in url]


def test_the_cap_still_bounds_the_boards_checked_per_company():
    # Ten boards that all look like this company's, none of which answers: at most six are read.
    co = cited(company("tempus.com", "Tempus AI"),
               *[f"https://boards.greenhouse.io/tempus{n}x" for n in range(10)])
    web = Web()
    assert run(ats.detect_for_company(web, co)) is None
    tried = {n for n in range(10) if any(f"tempus{n}x" in url for url in web.requested)}
    assert len(tried) <= ats.MAX_LEAD_BOARDS


# --------------------------------------------------------------------------
# R4. a cited board is remembered
# --------------------------------------------------------------------------

def _stored(co, provider="workday", token="tempus/wd5/Tempus_Careers", detected_by=ats.CITED_BY):
    co.ats_provider, co.ats_token, co.ats_detected_by = provider, token, detected_by
    return co


def test_a_board_found_by_its_cited_address_is_found_again_when_research_no_longer_cites_it():
    co = _stored(company("tempus.com", "Tempus AI"))
    co.careers_url = "https://tempus.com/careers"
    web = Web(posts=workday("tempus", "wd5", "Tempus_Careers", ["Data Engineer"]))
    found = run(ats.detect_for_company(web, co))
    assert found and found[:3] == ("workday", "tempus/wd5/Tempus_Careers", ats.CITED_BY)
    assert found[3] in (None, "", "https://tempus.com/careers")      # never replaces the careers page with nothing useful


def test_the_remembered_board_is_not_added_twice_when_research_cites_it_again():
    co = cited(_stored(company("tempus.com", "Tempus AI")), "https://tempus.wd5.myworkdayjobs.com/Tempus_Careers")
    web = Web(posts=workday("tempus", "wd5", "Tempus_Careers", ["Data Engineer"]))
    assert run(ats.detect_for_company(web, co))[:2] == ("workday", "tempus/wd5/Tempus_Careers")
    assert web.requested.count("https://tempus.wd5.myworkdayjobs.com/wday/cxs/tempus/Tempus_Careers/jobs") <= 2


def test_a_remembered_board_that_no_longer_answers_is_not_trusted():
    assert run(ats.detect_for_company(Web(), _stored(company("tempus.com", "Tempus AI")))) is None


def test_a_remembered_board_that_belongs_to_someone_else_is_refused_on_every_run():
    # Stored by an earlier, wrong decision (or edited by hand): the checks run again.
    co = _stored(company("tempus.com", "Tempus AI"), token="acmecorp/wd1/External")
    web = Web(posts=workday("acmecorp", "wd1", "External", ["Engineer"]))
    assert run(ats.detect_for_company(web, co)) is None


def test_a_remembered_board_on_an_open_slug_vendor_still_needs_the_ownership_proof():
    co = _stored(company("tempus.com", "Tempus AI"), provider="lever", token="tempus")
    web = Web(jsons={"https://api.lever.co/v0/postings/tempus?mode=json": (200, [
        {"id": "1", "text": "Data Engineer", "hostedUrl": "https://jobs.lever.co/tempus/1",
         "categories": {"location": "Chicago"}, "createdAt": 1765000000000, "descriptionPlain": "Build"}])})
    found = run(ats.detect_for_company(web, co))
    # Never accepted as a cited board. It may still be found by the name probe, which
    # discovery treats as a guess: nothing on it is verified or scored.
    assert found is None or found[2] == "token_probe"
    result = run(discover_jobs(web, co, found))
    assert counted(result) == [] and result.hiring_signal != "confirmed"


def test_a_board_that_was_probed_or_linked_is_not_treated_as_a_cited_one():
    co = _stored(company("tempus.com", "Tempus AI"), detected_by="token_probe")
    # a probed Workday board is not re-found from storage here: only the cited kind joins the leads
    assert run(ats.detect_for_company(Web(posts=workday("tempus", "wd5", "Tempus_Careers", ["Data Engineer"])), co)) is None


# --------------------------------------------------------------------------
# R5. the search answer is reused only for the same question
# --------------------------------------------------------------------------

class Search:
    def __init__(self, result=None):
        self.result = result or job_search.SearchResult(job_search.STATUS_EMPTY, calls=1)
        self.calls = []

    async def __call__(self, company, **kwargs):
        self.calls.append(kwargs)
        return self.result


def _answer(co, status="empty", days_old=1, **changes):
    stage = {"status": status, "at": (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(),
             "key": job_search.search_key(co), "leads": [], "boards": [], **changes}
    co.research_outcomes = {**co.research_outcomes, LEDGER_KEY: {"stages": {"grounded": stage}}}
    return co


def _asks(co):
    searcher = Search()
    run(discover_jobs(Web(default=(403, "")), co, None, searcher=searcher))
    return len(searcher.calls)


def test_the_key_names_the_company_and_the_prompt():
    a, b = company("acme.com", "Acme"), company("acme.com", "Acme Robotics")
    assert job_search.search_key(a) == job_search.search_key(company("ACME.com ", "  ACME  "))
    assert job_search.search_key(a) != job_search.search_key(b)
    assert job_search.search_key(a) != job_search.search_key(company("acme.io", "Acme"))
    assert job_search.prompt_version() in job_search.search_key(a)


def test_the_prompt_version_changes_when_the_prompt_does(monkeypatch):
    before = job_search.prompt_version()
    original = job_search.build_prompt
    monkeypatch.setattr(job_search, "build_prompt", lambda *a, **k: original(*a, **k) + "\nA new rule.")
    assert job_search.prompt_version() != before


def test_an_answer_for_the_same_company_and_prompt_is_reused():
    assert _asks(_answer(company(), "done", days_old=5)) == 0


def test_an_answer_saved_without_a_key_is_not_reused():
    co = _answer(company(), "done", days_old=1)
    del co.research_outcomes[LEDGER_KEY]["stages"]["grounded"]["key"]
    assert _asks(co) == 1


def test_an_answer_about_another_company_is_not_reused():
    other = company("old-brand.com", "Old Brand")
    co = company("renamed-brand.com", "Renamed Brand")
    _answer(co, "done", days_old=1, key=job_search.search_key(other),
            leads=[{"title": "Old Role", "url": "https://old-brand.com/careers/old-role", "grounded": True}])
    assert _asks(co) == 1


def test_a_renamed_company_asks_again():
    co = _answer(company("acme.com", "Acme"), "done", days_old=1)
    co.name = "Acme Robotics"
    assert _asks(co) == 1


def test_an_answer_to_an_older_prompt_is_not_reused(monkeypatch):
    co = _answer(company(), "done", days_old=1)
    original = job_search.build_prompt
    monkeypatch.setattr(job_search, "build_prompt", lambda *a, **k: original(*a, **k) + "\nA new rule.")
    assert _asks(co) == 1


@pytest.mark.parametrize("status,days,asked", [
    ("empty", 1, 0),            # fresh
    ("empty", 3, 1),            # an empty answer is stale after about two days...
    ("done", 3, 0),             # ...an answer that named openings is kept for a week
    ("done", 6, 0),
    ("done", 8, 1),
])
def test_an_empty_answer_goes_stale_sooner_than_one_that_found_openings(status, days, asked):
    assert _asks(_answer(company(), status, days_old=days)) == asked


def test_the_windows_are_what_the_review_asked_for():
    assert jobs_discovery.EMPTY_REUSE_DAYS == 2 and jobs_discovery.GROUNDED_REUSE_DAYS == 7


def test_a_new_answer_is_stored_with_its_key_so_the_next_run_can_reuse_it():
    co = company()
    searcher = Search(job_search.SearchResult(
        job_search.STATUS_DONE, calls=1, leads=[job_search.Lead("Backend Engineer", "https://acme.com/careers/be", grounded=True)]))
    result = run(discover_jobs(Web(pages={"https://acme.com/careers/be": job_page("Backend Engineer")}), co, None, searcher=searcher))
    assert result.ledger["stages"]["grounded"]["key"] == job_search.search_key(co)
    again = Search()
    run(discover_jobs(Web(pages={"https://acme.com/careers/be": job_page("Backend Engineer")}), co, None, searcher=again))
    assert again.calls == [], "the answer just paid for was repeated"


def test_the_search_stays_off_by_default(monkeypatch):
    monkeypatch.delenv(job_search.ENV_SWITCH, raising=False)
    assert job_search.enabled() is False
