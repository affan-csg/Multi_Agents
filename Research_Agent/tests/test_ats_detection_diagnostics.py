"""ATS detection records what it tried and saw (``csg.ats.diagnostics``), tells a board it could
not read from one that is not a board, follows more of the careers site, and keeps a board seen
but not confirmed as a label -- never as the company's ATS.

Offline: every fetch is a fake. The retry pause is zero in every test (conftest).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from csg import ats, pipeline
from csg.ats import diagnostics, workday
from csg.models import Company

WD_TOKEN = "acme/wd1/AcmeCareers"
WD_JOBS = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/jobs"
WD_LINK = "https://acme.wd1.myworkdayjobs.com/AcmeCareers"


class Fetcher:
    """Answers per address, in order: a list is consumed one answer per call, the last one repeating."""

    def __init__(self, gets: dict[str, Any] | None = None, posts: dict[str, Any] | None = None):
        self.gets = gets or {}
        self.posts = posts or {}
        self.calls: list[str] = []

    @staticmethod
    def _answer(table: dict[str, Any], url: str, default: tuple[int, Any]) -> tuple[int, Any]:
        value = table.get(url, default)
        if isinstance(value, list):
            return value.pop(0) if len(value) > 1 else value[0]
        return value

    async def get(self, url: str):
        self.calls.append(url)
        return self._answer(self.gets, url, (404, ""))

    async def get_json(self, url: str):
        self.calls.append(url)
        return self._answer(self.posts, url, (404, None))

    async def post_json(self, url: str, json_body: dict):
        self.calls.append(url)
        return self._answer(self.posts, url, (404, None))


def run_verify(fetcher, adapter=workday, provider="workday", token=WD_TOKEN):
    async def go():
        with diagnostics.recording() as log:
            ok = await diagnostics.checked_verify(fetcher, adapter, provider, token, step="careers_page", address=WD_LINK)
        return ok, log
    return asyncio.run(go())


# --- a board that cannot be read is not a board that does not exist -----------------------------

def test_a_board_that_answers_is_a_board():
    ok, log = run_verify(Fetcher(posts={WD_JOBS: (200, {"jobPostings": []})}))
    assert ok is True
    assert [a["result"] for a in log.attempts] == [diagnostics.BOARD]
    assert log.attempts[0]["statuses"] == [200]


def test_a_missing_board_is_not_a_board():
    ok, log = run_verify(Fetcher(posts={WD_JOBS: (404, None)}))
    assert ok is False
    assert log.attempts[0]["result"] == diagnostics.NOT_A_BOARD


def test_a_refusal_is_unreachable_and_is_not_asked_twice():
    fetcher = Fetcher(posts={WD_JOBS: (403, None)})
    ok, log = run_verify(fetcher)
    assert ok is False
    assert log.attempts[0]["result"] == diagnostics.UNREACHABLE
    assert log.attempts[0]["statuses"] == [403]
    assert fetcher.calls == [WD_JOBS]            # the fetcher keeps a 403 for an hour: a second ask reads the same


def test_a_throttle_is_asked_once_more_and_the_second_answer_counts():
    fetcher = Fetcher(posts={WD_JOBS: [(429, None), (200, {"jobPostings": []})]})
    ok, log = run_verify(fetcher)
    assert ok is True
    assert fetcher.calls == [WD_JOBS, WD_JOBS]
    assert log.attempts[0]["result"] == diagnostics.BOARD and log.attempts[0]["retried"] is True


def test_an_outage_that_continues_stays_unreachable_after_one_more_ask():
    fetcher = Fetcher(posts={WD_JOBS: (503, None)})
    ok, log = run_verify(fetcher)
    assert ok is False
    assert len(fetcher.calls) == 2
    assert log.attempts[0]["result"] == diagnostics.UNREACHABLE and log.attempts[0]["retried"] is True


def test_a_failure_inside_verify_is_recorded_and_raised_as_before():
    class Broken:
        async def verify(self, fetcher, token):
            raise RuntimeError("boom")

    async def go():
        with diagnostics.recording() as log:
            with pytest.raises(RuntimeError) as seen:
                await diagnostics.checked_verify(Fetcher(), Broken(), "workday", WD_TOKEN, step="cited_lead")
        return log, seen.value

    log, error = asyncio.run(go())
    assert log.attempts[0]["result"] == diagnostics.ERROR and log.attempts[0]["error"] == "RuntimeError"
    diagnostics.note_failure("cited_lead", "workday", WD_TOKEN, error)       # already recorded: not twice
    assert len(log.attempts) == 1


def test_nothing_is_recorded_outside_a_recording():
    diagnostics.note_attempt(step="x", provider="workday", token="t", result="board")
    diagnostics.note_page(step="careers_scan", url="u", status=200)         # no error, no state


def test_the_log_is_bounded():
    with diagnostics.recording() as log:
        for index in range(diagnostics.MAX_ATTEMPTS + 5):
            diagnostics.note_attempt(step="token_probe", provider="greenhouse", token=str(index), result="not_a_board")
    assert len(log.attempts) == diagnostics.MAX_ATTEMPTS and log.dropped == 5


# --- detection keeps its answers and shows why it had none --------------------------------------

def _careers_with_workday() -> Fetcher:
    return Fetcher(gets={"https://acme.com": (200, f'<a href="{WD_LINK}">Jobs</a>')},
                   posts={WD_JOBS: (503, None)})


def test_a_linked_board_that_could_not_be_read_is_still_no_detection_but_is_on_record():
    fetcher = _careers_with_workday()

    async def go():
        with diagnostics.recording() as log:
            return await ats.detect(fetcher, "acme.com", name="Acme"), log

    result, log = asyncio.run(go())
    assert result is None                                        # nothing is claimed
    unreachable = [a for a in log.attempts if a["result"] == diagnostics.UNREACHABLE]
    assert unreachable and unreachable[0]["provider"] == "workday" and unreachable[0]["token"] == WD_TOKEN
    assert unreachable[0]["step"] == "careers_page" and unreachable[0]["statuses"] == [503]
    assert any(p["url"] == "https://acme.com" and p["status"] == 200 for p in log.pages)


def test_a_linked_board_that_answers_after_a_throttle_is_detected():
    fetcher = Fetcher(gets={"https://acme.com": (200, f'<a href="{WD_LINK}">Jobs</a>')},
                      posts={WD_JOBS: [(429, None), (200, {"jobPostings": []})]})
    assert asyncio.run(ats.detect(fetcher, "acme.com", name="Acme"))[:3] == ("workday", WD_TOKEN, "careers_page")


# --- what a page shows without running its scripts ----------------------------------------------

def test_page_signals_list_script_and_frame_hosts_and_job_id_parameters():
    body = (
        '<script src="https://www.googletagmanager.com/gtm.js"></script>'
        '<script src="/static/app.js"></script>'
        '<iframe src="//jobs.vendor.example/embed"></iframe>'
        '<a href="/careers/job?gh_jid=1">A</a><a href="/careers/job?gh_jid=2">B</a>'
    )
    signals = diagnostics.page_signals("https://acme.com/careers", 200, body)
    assert signals["script_hosts"] == ["googletagmanager.com", "jobs.vendor.example"]
    assert signals["job_id_params"] == {"gh_jid": 2}
    assert signals["bytes"] == len(body) and "final_host" not in signals or signals["final_host"] is None


def test_page_signals_name_the_host_a_redirect_ended_on():
    signals = diagnostics.page_signals("https://acme.com", 200, "<p>hi</p>", "https://www.other.example/")
    assert signals["final_host"] == "other.example"


# --- more of the careers site is followed -------------------------------------------------------

def test_subpage_names_beyond_open_positions_are_followed_after_the_usual_ones():
    body = (
        '<a href="/about">About</a>'
        '<a href="/job-postings/">Jobs</a>'
        '<a href="/open-positions/">Positions</a>'
        '<a href="/careers/open-roles">Roles</a>'
        '<a href="/jobs">All</a>'
        '<a href="/jobs/12345">One job</a>'
        '<a href="/blog/jobs-report-2026">Blog</a>'
    )
    subs = ats._candidate_subpages("https://acme.com/careers", body)
    assert subs[0] == "https://acme.com/open-positions/"          # the names tried before are still first
    assert subs == ["https://acme.com/open-positions/", "https://acme.com/job-postings/",
                    "https://acme.com/careers/open-roles"]
    wide = ats._candidate_subpages("https://acme.com/careers", '<a href="/jobs">x</a><a href="/jobs/12345">y</a>')
    assert wide == ["https://acme.com/jobs"]                       # one job's own page is not a listing


def test_a_page_does_not_follow_a_link_to_itself():
    assert ats._candidate_subpages("https://acme.com/open-positions/", '<a href="/open-positions/">x</a>') == []


def test_detect_follows_a_job_postings_page_to_the_board():
    fetcher = Fetcher(
        gets={"https://acme.com": (200, '<a href="/job-postings/">Join us</a>'),
              "https://acme.com/job-postings/": (200, '<a href="https://jobs.lever.co/acme">Apply</a>')},
        posts={"https://api.lever.co/v0/postings/acme?mode=json": (200, [{"id": "1"}])},
    )
    assert asyncio.run(ats.detect(fetcher, "acme.com", name="Acme"))[:3] == ("lever", "acme", "careers_page")


def _company(**fields) -> Company:
    return Company(domain="acme.com", name="Acme", **fields)


def test_a_jobs_page_of_its_own_that_research_cited_is_read_for_a_board():
    company = _company(research_outcomes={"open_roles": {"status": "accepted_and_mapped",
                                                         "source_url": "https://acme.com/job-postings/"}})
    fetcher = Fetcher(
        gets={"https://acme.com/job-postings/": (200, '<a href="https://jobs.lever.co/acme">Apply</a>')},
        posts={"https://api.lever.co/v0/postings/acme?mode=json": (200, [{"id": "1"}])},
    )
    result = asyncio.run(ats.detect_for_company(fetcher, company))
    assert result[:3] == ("lever", "acme", "careers_page")


def test_a_cited_page_on_another_host_is_never_fetched():
    company = _company(research_outcomes={"open_roles": {"status": "accepted_and_mapped",
                                                         "source_url": "https://aggregator.example/job-postings/acme"}})
    fetcher = Fetcher()
    asyncio.run(ats.detect_for_company(fetcher, company))
    assert not any("aggregator.example" in call for call in fetcher.calls)


def test_a_cited_page_of_its_own_that_is_not_about_jobs_is_not_added():
    assert ats._is_own_jobs_page("https://acme.com/blog/q3-results", ("acme.com",)) is False
    assert ats._is_own_jobs_page("https://acme.com/company/careers", ("acme.com",)) is True
    assert ats._is_own_jobs_page("https://careers.acme.com/", ("acme.com",)) is False        # no jobs word in the path
    assert ats._is_own_jobs_page("ftp://acme.com/jobs", ("acme.com",)) is False


# --- a board link under a language prefix -------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://ats.rippling.com/seamless/jobs", [("rippling", "seamless")]),
    ("https://ats.rippling.com/en-GB/seamless/jobs", [("rippling", "seamless")]),
    ("https://ats.rippling.com/fr/seamless/jobs/abc-123", [("rippling", "seamless")]),
    ("https://ats.rippling.com/seamless", []),
])
def test_rippling_links_are_read_with_or_without_a_language_prefix(url, expected):
    assert ats.board_links(url) == expected


# --- a board seen but not confirmed is a label, not an ATS --------------------------------------

def _summary(log=None, ats_result=None, recorded=None, ledger=None):
    return diagnostics.summarize(log or diagnostics.Log(), ats_result=ats_result, recorded_provider=recorded,
                                 ledger=ledger or {})


def test_a_guessed_board_that_listed_openings_but_is_unproven_is_a_candidate():
    record = _summary(ats_result=("rippling", "seamless", "token_probe", None),
                      ledger={"stages": {"ats": {"status": "unproven", "provider": "rippling", "listed": 8}}})
    assert record["ats_candidate"] == {"provider": "rippling", "token": "seamless", "detected_by": "token_probe",
                                       "state": "unproven_openings", "listed": 8}


def test_a_guess_that_listed_nothing_says_nothing_and_is_not_a_candidate():
    record = _summary(ats_result=("workable", "trustwave", "token_probe", None),
                      ledger={"stages": {"ats": {"status": "empty"}}})
    assert "ats_candidate" not in record


def test_a_cited_board_that_is_empty_is_a_candidate_with_that_state():
    record = _summary(ats_result=("greenhouse", "sproutsocialprospects", "cited_source", None),
                      ledger={"stages": {"ats": {"status": "empty"}}})
    assert record["ats_candidate"]["state"] == "cited_empty"


def test_a_board_the_company_linked_but_could_not_be_read_is_a_candidate():
    log = diagnostics.Log(attempts=[
        {"step": "token_probe", "provider": "workable", "token": "arctic-wolf", "result": "not_a_board"},
        {"step": "careers_page", "provider": "workday", "token": "arcticwolf/wd1/External",
         "result": "unreachable", "statuses": [403]}])
    record = _summary(log)
    assert record["ats_candidate"] == {"provider": "workday", "token": "arcticwolf/wd1/External",
                                       "detected_by": "careers_page", "state": "unreachable", "statuses": [403]}


def test_a_cited_board_that_listed_openings_but_was_refused_as_unproven_is_still_remembered():
    """bark.us: research cited ats.rippling.com/bark-technologies-inc, which listed 4 openings, but nothing
    showed it is Bark's (its site refused every request), so detection dropped it and went on to guess an empty
    Greenhouse board. The cited board left no trace; now it is a label, still never an ATS and never counted."""
    log = diagnostics.Log(attempts=[
        {"step": "cited_lead", "provider": "rippling", "token": "bark-technologies-inc", "result": "board"},
        {"step": "cited_lead_fetch", "provider": "rippling", "token": "bark-technologies-inc",
         "result": "read", "count": 4},
        {"step": "token_probe", "provider": "greenhouse", "token": "bark", "result": "board"},
        {"step": "token_probe_fetch", "provider": "greenhouse", "token": "bark", "result": "empty", "count": 0}])
    record = _summary(log, ats_result=("greenhouse", "bark", "token_probe", None),
                      ledger={"stages": {"ats": {"status": "empty", "provider": "greenhouse"}}})
    assert record["ats_candidate"] == {"provider": "rippling", "token": "bark-technologies-inc",
                                       "detected_by": "cited_lead", "state": "cited_unproven", "listed": 4}


def test_a_cited_board_that_listed_nothing_or_does_not_exist_is_not_remembered_as_a_candidate():
    empty = diagnostics.Log(attempts=[
        {"step": "cited_lead", "provider": "greenhouse", "token": "qgenda", "result": "board"},
        {"step": "cited_lead_fetch", "provider": "greenhouse", "token": "qgenda", "result": "empty", "count": 0}])
    missing = diagnostics.Log(attempts=[
        {"step": "cited_lead", "provider": "greenhouse", "token": "qgenda", "result": "not_a_board", "statuses": [404]}])
    assert "ats_candidate" not in _summary(empty)
    assert "ats_candidate" not in _summary(missing)


def test_a_recorded_ats_has_no_candidate():
    log = diagnostics.Log(attempts=[{"step": "careers_page", "provider": "workday", "token": "t", "result": "unreachable"}])
    assert "ats_candidate" not in _summary(log, recorded="greenhouse")
    cited = diagnostics.Log(attempts=[{"step": "cited_lead_fetch", "provider": "rippling", "token": "t",
                                       "result": "read", "count": 3}])
    assert "ats_candidate" not in _summary(cited, recorded="greenhouse")


def test_the_stored_record_cannot_be_mistaken_for_a_research_field():
    record = _summary(ats_result=("greenhouse", "x", "cited_source", None),
                      ledger={"stages": {"ats": {"status": "empty"}}})
    # Other readers of research_outcomes look for these on a field's outcome.
    for key in ("status", "source_url", "candidate", "first_answer", "open_roles_source_url"):
        assert key not in record


def test_attach_keeps_the_record_beside_the_rest_and_never_raises():
    company = _company(research_outcomes={"description": {"status": "accepted_and_mapped"}})
    log = diagnostics.Log(attempts=[{"step": "token_probe", "provider": "greenhouse", "token": "acme",
                                     "result": "not_a_board"}])
    diagnostics.attach(company, log, ats_result=None, ledger=None)
    assert company.research_outcomes["description"] == {"status": "accepted_and_mapped"}
    assert company.research_outcomes[diagnostics.KEY]["attempts"][0]["token"] == "acme"
    diagnostics.attach(object(), log, ats_result=None, ledger=None)          # a company it cannot write to


# --- only a board someone pointed at is asked twice ---------------------------------------------

class _Pauses:
    """Stands in for asyncio inside diagnostics: records the pauses instead of waiting."""

    def __init__(self):
        self.seconds: list[float] = []

    async def sleep(self, seconds):
        self.seconds.append(seconds)


def test_the_pause_before_the_second_ask_is_the_configured_one_and_happens_once(monkeypatch):
    pauses = _Pauses()
    monkeypatch.setattr(diagnostics, "asyncio", pauses)
    monkeypatch.setattr(diagnostics, "RETRY_DELAY_SECONDS", 2.5)
    fetcher = Fetcher(posts={WD_JOBS: [(429, None), (200, {"jobPostings": []})]})
    ok, _ = run_verify(fetcher)
    assert ok is True and pauses.seconds == [2.5]


def test_a_board_is_paused_for_once_however_many_places_meet_it(monkeypatch):
    pauses = _Pauses()
    monkeypatch.setattr(diagnostics, "asyncio", pauses)
    fetcher = Fetcher(posts={WD_JOBS: (503, None)})

    async def go():
        with diagnostics.recording() as log:
            for step in ("careers_page", "cited_lead", "stored_board"):
                await diagnostics.checked_verify(fetcher, workday, "workday", WD_TOKEN, step=step)
        return log

    log = asyncio.run(go())
    assert pauses.seconds == [diagnostics.RETRY_DELAY_SECONDS]                 # one pause, not three
    assert fetcher.calls.count(WD_JOBS) == 4                                   # 2 for the first meeting, 1 each after
    assert [a.get("retried") for a in log.attempts] == [True, None, None]
    assert all(a["result"] == diagnostics.UNREACHABLE for a in log.attempts)


def test_two_different_boards_are_each_paused_for(monkeypatch):
    pauses = _Pauses()
    monkeypatch.setattr(diagnostics, "asyncio", pauses)
    other = "https://other.wd1.myworkdayjobs.com/wday/cxs/other/Site/jobs"
    fetcher = Fetcher(posts={WD_JOBS: (503, None), other: (503, None)})

    async def go():
        with diagnostics.recording():
            await diagnostics.checked_verify(fetcher, workday, "workday", WD_TOKEN, step="careers_page")
            await diagnostics.checked_verify(fetcher, workday, "workday", "other/wd1/Site", step="careers_page")

    asyncio.run(go())
    assert len(pauses.seconds) == 2


def test_a_stored_board_that_answers_after_a_throttle_is_kept_and_its_read_is_recorded():
    company = _company(ats_provider="workday", ats_token=WD_TOKEN, ats_detected_by="careers_page",
                       careers_url="https://acme.com/careers")
    fetcher = Fetcher(posts={WD_JOBS: [(429, None), (200, {"total": 1, "jobPostings": [
        {"title": "Role", "externalPath": "/job/x/Role_R-1", "locationsText": "Chicago, IL"}]})]})

    async def go():
        with diagnostics.recording() as log:
            return await ats.detect_for_company(fetcher, company), log

    result, log = asyncio.run(go())
    assert result[:3] == ("workday", WD_TOKEN, "careers_page")
    steps = {a["step"]: a for a in log.attempts}
    assert steps["stored_board"]["result"] == diagnostics.BOARD and steps["stored_board"]["retried"] is True
    assert steps["stored_board_fetch"]["result"] == diagnostics.READ and steps["stored_board_fetch"]["count"] == 1

GH_JOBS = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"


def test_a_guessed_board_is_never_asked_twice():
    fetcher = Fetcher(posts={GH_JOBS: (503, None)})

    async def go():
        with diagnostics.recording() as log:
            return await ats.detect(fetcher, "acme.com", name="Acme"), log

    result, log = asyncio.run(go())
    assert result is None
    assert fetcher.calls.count(GH_JOBS) == 1                       # a guess that fails says nothing; no second ask
    guesses = [a for a in log.attempts if a["step"] == "token_probe"]
    assert guesses and guesses[0]["result"] == diagnostics.UNREACHABLE
    assert not any(a.get("retried") for a in log.attempts)


def test_the_steps_that_are_asked_again_are_the_ones_with_an_address():
    assert set(diagnostics.RETRY_STEPS) == {"careers_page", "cited_lead", "stored_board"}


def test_guessed_boards_that_do_not_exist_are_counted_not_listed():
    fetcher = Fetcher()                                            # everything is a 404

    async def go():
        with diagnostics.recording() as log:
            await ats.detect(fetcher, "acme.com", name="Acme")
        return log

    log = asyncio.run(go())
    assert log.not_a_board.get("greenhouse", 0) >= 1 and log.not_a_board.get("lever", 0) >= 1
    assert not [a for a in log.attempts if a["step"] == "token_probe"]
    record = _summary(log)
    assert record["probes_not_a_board"]["greenhouse"] == log.not_a_board["greenhouse"]
    assert "ats_candidate" not in record


# --- a linked or cited board that answers with an error -----------------------------------------

def _linked_workday(status: int) -> Fetcher:
    return Fetcher(gets={"https://acme.com": (200, f'<a href="{WD_LINK}">Jobs</a>')}, posts={WD_JOBS: (status, None)})


@pytest.mark.parametrize("status,state", [
    (403, "unreachable"), (429, "unreachable"), (503, "unreachable"),
    (422, "rejected"), (400, "rejected"), (401, "rejected"), (405, "rejected"),
    (404, None), (410, None),                       # no such board: nothing to say the company uses it
])
def test_a_linked_board_that_answers_with_an_error_is_shown_as_seen_unless_it_does_not_exist(status, state):
    async def go():
        with diagnostics.recording() as log:
            return await ats.detect(_linked_workday(status), "acme.com", name="Acme"), log

    result, log = asyncio.run(go())
    assert result is None                                          # never detected, whatever the answer
    candidate = _summary(log).get("ats_candidate")
    assert (candidate["state"] if candidate else None) == state
    if candidate:
        assert candidate["provider"] == "workday" and candidate["token"] == WD_TOKEN
        assert candidate["detected_by"] == "careers_page"


def test_a_rejected_board_with_a_no_such_board_answer_beside_it_is_not_shown():
    log = diagnostics.Log(attempts=[{"step": "careers_page", "provider": "workday", "token": "t",
                                     "result": "not_a_board", "statuses": [422, 404]}])
    assert "ats_candidate" not in _summary(log)


def test_a_guess_that_is_rejected_is_not_a_candidate():
    log = diagnostics.Log(attempts=[{"step": "token_probe", "provider": "workable", "token": "t",
                                     "result": "not_a_board", "statuses": [422]}])
    assert "ats_candidate" not in _summary(log)


# --- research cited the address (the DataRobot / Tempus shape) ----------------------------------

def _cited(url: str = WD_LINK) -> Company:
    return _company(research_outcomes={"open_roles": {"status": "accepted_and_mapped", "source_url": url}})


def _detect_cited(status_sequence):
    fetcher = Fetcher(posts={WD_JOBS: status_sequence})

    async def go():
        with diagnostics.recording() as log:
            return await ats.detect_for_company(fetcher, _cited()), log

    return asyncio.run(go())


@pytest.mark.parametrize("status,state", [(403, "unreachable"), (503, "unreachable"), (422, "rejected"), (404, None)])
def test_a_cited_board_that_cannot_be_read_is_on_record_and_never_detected(status, state):
    result, log = _detect_cited((status, None))
    assert result is None
    candidate = _summary(log).get("ats_candidate")
    assert (candidate["state"] if candidate else None) == state
    if candidate:
        assert candidate["detected_by"] == "cited_lead" and candidate["token"] == WD_TOKEN


def test_a_cited_board_that_answers_after_a_throttle_is_detected_as_cited():
    result, log = _detect_cited([(429, None), (200, {"jobPostings": []})])
    assert result[:3] == ("workday", WD_TOKEN, "cited_source")
    verify = next(a for a in log.attempts if a["step"] == "cited_lead")
    assert verify["result"] == diagnostics.BOARD and verify["retried"] is True


# --- reading a board is recorded, and an unread board is not an empty one -----------------------

def _workday_postings(n: int, total: int | None = None):
    return (200, {"total": n if total is None else total,
                  "jobPostings": [{"title": f"Role {i}", "externalPath": f"/job/x/Role-{i}_R-{i}",
                                   "locationsText": "Chicago, IL"} for i in range(n)]})


def _fetch(reply, provider="workday", token=WD_TOKEN):
    fetcher = Fetcher(posts={WD_JOBS: reply})

    async def go():
        with diagnostics.recording() as log:
            return await ats.fetch_postings(fetcher, "acme.com", provider, token), log

    return asyncio.run(go())


def test_a_board_that_was_read_records_how_many_openings():
    postings, log = _fetch(_workday_postings(2))
    assert len(postings) == 2
    assert log.attempts[0]["step"] == "fetch" and log.attempts[0]["result"] == diagnostics.READ
    assert log.attempts[0]["count"] == 2 and "board_total" not in log.attempts[0]


def test_a_board_that_lists_more_than_was_read_records_its_own_total():
    postings, log = _fetch(_workday_postings(2, total=5))
    assert len(postings) == 2 and log.attempts[0]["board_total"] == 5


def test_a_board_that_lists_nothing_is_empty():
    postings, log = _fetch((200, {"total": 0, "jobPostings": []}))
    assert list(postings) == []
    assert log.attempts[0]["result"] == diagnostics.EMPTY and log.attempts[0]["statuses"] == [200]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_board_that_refused_the_read_is_unreachable_not_empty(status):
    """The Fortra shape: a linked board that 'lists no open postings' because nothing could be read."""
    postings, log = _fetch((status, None))
    assert list(postings) == []                                    # what job discovery gets is unchanged
    assert log.attempts[0]["result"] == diagnostics.UNREACHABLE and log.attempts[0]["statuses"] == [status]


def test_a_failure_while_reading_a_board_is_recorded_and_raised():
    class Broken:
        async def fetch(self, fetcher, domain, token):
            raise ValueError("bad page")

    async def go():
        with diagnostics.recording() as log:
            with pytest.raises(ValueError):
                await diagnostics.checked_fetch(Fetcher(), Broken(), "workday", "acme.com", WD_TOKEN)
        return log

    attempt = asyncio.run(go()).attempts[0]
    assert attempt["result"] == diagnostics.ERROR and attempt["error"] == "ValueError"


def test_reading_a_board_records_nothing_outside_a_recording():
    postings = asyncio.run(ats.fetch_postings(Fetcher(posts={WD_JOBS: _workday_postings(1)}), "acme.com", "workday", WD_TOKEN))
    assert len(postings) == 1


# --- evidence never changes what the adapter or the caller gets ---------------------------------

def test_a_read_that_returns_something_unexpected_is_passed_on_untouched():
    marker = object()

    class Odd:
        async def fetch(self, fetcher, domain, token):
            return marker

    async def go():
        with diagnostics.recording() as log:
            return await diagnostics.checked_fetch(Fetcher(), Odd(), "workday", "acme.com", WD_TOKEN), log

    got, log = asyncio.run(go())
    assert got is marker and log.attempts == []                     # nothing to count: nothing recorded, nothing raised


def test_an_answer_with_no_readable_status_still_reaches_the_adapter_and_is_not_counted():
    class Strange(Fetcher):
        async def post_json(self, url, json_body):
            return "not-a-status", {"jobPostings": []}

    ok, log = run_verify(Strange())
    assert ok is False                                              # the adapter judged the answer, as it always did
    assert log.attempts[0]["result"] == diagnostics.NOT_A_BOARD and "statuses" not in log.attempts[0]


def test_a_careers_page_that_cannot_be_read_is_not_recorded_and_does_not_raise():
    with diagnostics.recording() as log:
        diagnostics.record_page("https://acme.com/careers", 200, object())
        diagnostics.record_page("https://acme.com/careers", 200, b"<script src='x'></script>")
        diagnostics.record_page("https://acme.com/careers", 200, "<p>fine</p>")
    assert [p["bytes"] for p in log.pages] == [len("<p>fine</p>")]


# --- the status recorder hands the fetcher's own methods through --------------------------------

def test_the_status_recorder_passes_get_page_through_only_when_the_fetcher_has_it():
    class WithPage(Fetcher):
        async def get_page(self, url):
            return 503, "", url

    recorder = diagnostics._StatusRecorder(WithPage())
    assert asyncio.run(recorder.get_page("https://acme.com")) == (503, "", "https://acme.com")
    assert recorder.statuses == [503]
    assert not hasattr(diagnostics._StatusRecorder(Fetcher()), "get_page")


# --- one record continues from detection into job discovery -------------------------------------

def test_a_recording_can_be_continued_and_is_not_written_outside_one():
    with diagnostics.recording() as log:
        diagnostics.note_attempt(step="careers_page", provider="lever", token="a", result="board")
    diagnostics.note_attempt(step="lost", provider="lever", token="b", result="board")
    with diagnostics.recording(log) as same:
        diagnostics.note_attempt(step="fetch", provider="lever", token="a", result="read")
    assert same is log and [a["step"] for a in log.attempts] == ["careers_page", "fetch"]


def test_the_board_scan_and_board_read_done_by_job_discovery_are_recorded():
    """Detection found no board; a job page's own link to one does, during job discovery."""
    from csg.jobs_discovery import discover_jobs
    from jobweb import Web, job_page

    lever_jobs = "https://api.lever.co/v0/postings/acme?mode=json"
    posting = {"id": "1", "text": "Engineer", "hostedUrl": "https://jobs.lever.co/acme/1",
               "categories": {"location": "Remote", "team": "Eng"}, "descriptionPlain": "Build things",
               "createdAt": 1765000000000}
    status, page = job_page("Engineer")
    web = Web(
        pages={"https://acme.com/careers": (200, '<a href="https://acme.com/careers/jobs/123-engineer">Engineer</a>'),
               "https://acme.com/careers/jobs/123-engineer": (status, page + '<a href="https://jobs.lever.co/acme">Board</a>')},
        jsons={lever_jobs: (200, [posting])},
    )
    co = _company(careers_url="https://acme.com/careers")

    async def go():
        with diagnostics.recording() as log:
            return await discover_jobs(web, co, None), log

    result, log = asyncio.run(go())
    steps = [(a["step"], a["provider"], a["result"]) for a in log.attempts]
    assert ("careers_page", "lever", diagnostics.BOARD) in steps       # the scan of the job page's link
    assert ("fetch", "lever", diagnostics.READ) in steps               # the read of that board
    assert result.ats_provider == "lever"                              # and what job discovery concludes is as before


# --- the pipeline keeps the record and changes nothing it recorded ------------------------------

class _Conn:
    def commit(self): pass
    def upsert(self, *a, **k): return []
    def select(self, *a, **k): return []
    def update(self, *a, **k): pass


class _Stop(Exception):
    """Raised where the pipeline first saves the company after the job stage."""


def _run_pipeline_to_the_save(monkeypatch, *, detect_note, discover_note, ledger):
    company = Company(domain="acme.com", name="Acme")

    async def detect(*_args, **_kwargs):
        diagnostics.note_attempt(**detect_note)
        return None

    async def discover(*_args, **_kwargs):
        diagnostics.note_attempt(**discover_note)
        return SimpleNamespace(
            ats_provider=None, ats_token=None, ats_detected_by=None, careers_url=None, method="unknown",
            source=None, hiring_signal="unknown", notes=None, postings=[], outcome="incomplete_sources_inaccessible",
            ledger=ledger)

    def stop(_conn, _company):
        raise _Stop

    monkeypatch.setattr(pipeline.ats, "detect", detect)
    monkeypatch.setattr(pipeline, "discover_jobs", discover)
    monkeypatch.setattr(pipeline.db, "get_company", lambda _c, _d: company)
    monkeypatch.setattr(pipeline.db, "upsert_company", stop)
    with pytest.raises(_Stop):
        asyncio.run(pipeline._process_one(
            fetcher=None, conn=_Conn(), cfg=SimpleNamespace(classify=lambda *_: []), company=company,
            stats=pipeline.Stats(), now=datetime(2026, 12, 13), run_id="run-1", force=False))
    return company


def test_the_pipeline_stores_one_record_across_detection_and_job_discovery(monkeypatch):
    company = _run_pipeline_to_the_save(
        monkeypatch,
        detect_note=dict(step="careers_page", provider="workday", token=WD_TOKEN, result="unreachable", statuses=[503]),
        discover_note=dict(step="fetch", provider="lever", token="acme", result="unreachable", count=0, statuses=[403]),
        ledger={"stages": {"ats": {"status": "not_detected"}}})

    record = company.research_outcomes[diagnostics.KEY]
    assert [a["step"] for a in record["attempts"]] == ["careers_page", "fetch"]       # both stages, one record
    assert record["ats_candidate"]["provider"] == "workday" and record["ats_candidate"]["state"] == "unreachable"
    # A label, nothing more: nothing the pipeline recorded about the company's ATS or hiring moved.
    assert company.ats_provider is None and company.ats_token is None and company.ats_detected_by is None
    assert company.hiring_signal == "unknown" and company.job_discovery_method == "unknown"


def test_the_pipeline_record_has_no_candidate_when_an_ats_was_recorded(monkeypatch):
    company = Company(domain="acme.com", name="Acme")

    async def detect(*_args, **_kwargs):
        diagnostics.note_attempt(step="careers_page", provider="workday", token=WD_TOKEN, result="unreachable",
                                 statuses=[503])
        return ("lever", "acme", "careers_page", None)

    async def discover(*_args, **_kwargs):
        return SimpleNamespace(
            ats_provider="lever", ats_token="acme", ats_detected_by="careers_page", careers_url=None, method="ats",
            source="lever", hiring_signal="confirmed", notes=None, postings=[], outcome="verified_ats",
            ledger={"stages": {"ats": {"status": "done"}}})

    def stop(_conn, _company):
        raise _Stop

    monkeypatch.setattr(pipeline.ats, "detect", detect)
    monkeypatch.setattr(pipeline, "discover_jobs", discover)
    monkeypatch.setattr(pipeline.db, "get_company", lambda _c, _d: company)
    monkeypatch.setattr(pipeline.db, "upsert_company", stop)
    with pytest.raises(_Stop):
        asyncio.run(pipeline._process_one(
            fetcher=None, conn=_Conn(), cfg=SimpleNamespace(classify=lambda *_: []), company=company,
            stats=pipeline.Stats(), now=datetime(2026, 12, 13), run_id="run-1", force=False))
    assert company.ats_provider == "lever"
    assert "ats_candidate" not in company.research_outcomes[diagnostics.KEY]


def test_a_stored_record_does_not_feed_back_into_the_next_runs_leads():
    """The record names addresses; none of them may become a lead for the next detection."""
    from csg import research_jobs
    company = _company(research_outcomes={diagnostics.KEY: {
        "version": 1, "attempts": [{"step": "careers_page", "provider": "workday", "token": WD_TOKEN,
                                    "address": WD_LINK, "result": "unreachable"}],
        "pages": [{"step": "careers_scan", "url": "https://acme.com/careers", "status": 200}],
        "ats_candidate": {"provider": "workday", "token": WD_TOKEN, "state": "unreachable"}}})
    assert research_jobs.lead_urls(company) == []
    fetcher = Fetcher()
    asyncio.run(ats.detect_for_company(fetcher, company))
    assert not any("myworkdayjobs" in call for call in fetcher.calls)
