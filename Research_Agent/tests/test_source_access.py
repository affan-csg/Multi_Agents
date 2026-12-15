"""A source that could not be read is said as what happened, and a source that only refuses is not asked again.

The records here have the shape of the ones the 2026-12-14 GA run saved (``research_outcomes["_ats_detection"]``):
bark.us and bluefin.com refused every careers path with 403, cardlytics.com's Workday board answered 429,
truststamp.ai served one script shell at every address, codoxo.com's page loads TriNet Hire, riskonnect.com and
oversight.com link ADP. None of this reaches the network.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats, source_access as sa
from csg.ats import diagnostics
from csg.jobs_discovery import discover_jobs
from jobweb import Web, company


def run(coro):
    return asyncio.run(coro)


def page(url, status, **extra):
    return {"step": "careers_scan", "url": url, "status": status, "bytes": 0 if status != 200 else 200_000, **extra}


def outcomes(pages=(), attempts=(), **record):
    return {"_ats_detection": {"version": 1, "pages": list(pages), "attempts": list(attempts), **record}}


GUESSED = [page("https://careers.bark.us", 0), page("https://jobs.bark.us", 0)]


# --- the explicit status ---------------------------------------------------------------------------

def test_a_site_that_refuses_every_careers_path_is_blocked_403_with_the_address_and_why():
    pages = [page(f"https://bark.us{path}", 403) for path in ("", "/careers", "/jobs")] + GUESSED
    pages[2]["skipped"] = "host_blocked"
    result = sa.access_status(outcomes(pages))
    assert result["status"] == sa.BLOCKED_403 and result["label"] == "Blocked (403)"
    assert result["url"] == "https://bark.us" and result["http_status"] == 403 and result["kind"] == "careers_page"
    assert result["urls"] == ["https://bark.us", "https://bark.us/careers", "https://bark.us/jobs"]
    assert "403" in result["reason"] and "bot protection" in result["reason"]
    assert result["requests_skipped"] == 1 and result["manual_review"] is True
    assert "browser" in result["next_step"]


def test_a_throttled_board_the_companys_pages_link_is_rate_limited_even_when_the_site_itself_is_readable():
    address = "https://cardlytics.wd5.myworkdayjobs.com/en-US/CardlyticsExternalCareerSite/job/Engineer_JR1"
    result = sa.access_status(outcomes(
        [page("https://cardlytics.com", 200), page("https://cardlytics.com/jobs", 404)],
        [{"step": "careers_page", "provider": "workday", "token": "cardlytics/wd5/Site", "result": "unreachable",
          "address": address, "statuses": [429]},
         {"step": "cited_lead", "provider": "workday", "token": "cardlytics/wd5/Site", "result": "unreachable",
          "address": address, "statuses": [429]}]))
    assert result["status"] == sa.RATE_LIMITED and result["label"] == "Rate limited (429)"
    assert result["kind"] == "job_board" and result["url"] == address and result["http_status"] == 429
    assert "Workday" in result["reason"] and "Temporary" in result["next_step"]
    assert len(result["sources"]) == 1                      # the same board met twice is one source


def test_a_script_shell_served_at_every_address_requires_javascript_old_record_and_new():
    old = [page("https://truststamp.ai", 200, bytes=3161)] + [
        page(f"https://truststamp.ai{p}", 200, bytes=3161, same_as="https://truststamp.ai") for p in ("/careers", "/jobs")]
    new = [page("https://truststamp.ai", 200, bytes=3161, js_shell=True, text_chars=0)]
    for pages in (old, new):
        result = sa.access_status(outcomes(pages + [page("https://careers.truststamp.ai", 0)]))
        assert result["status"] == sa.JS_REQUIRED and result["label"] == "JavaScript required"
        assert result["url"] == "https://truststamp.ai" and "script" in result["reason"] and "browser" in result["reason"]


def test_a_bot_check_page_served_in_place_of_the_careers_page_is_access_denied():
    result = sa.access_status(outcomes([page("https://acme.com/careers", 200, bytes=4000, block_page=True)]))
    assert result["status"] == sa.ACCESS_DENIED and result["http_status"] is None
    assert "bot-check" in result["reason"]
    assert sa.access_status(outcomes([page("https://acme.com", 401)]))["status"] == sa.ACCESS_DENIED


def test_a_server_error_or_a_silent_site_is_source_unavailable():
    assert sa.access_status(outcomes([page("https://acme.com", 503)]))["status"] == sa.UNAVAILABLE
    silent = [page("https://acme.com", 0), page("https://acme.com/careers", 0)]
    result = sa.access_status(outcomes(silent))
    assert result["status"] == sa.UNAVAILABLE and result["label"] == "Source unavailable"


def test_blocked_is_never_said_of_no_careers_page_or_of_a_page_that_lists_no_jobs():
    # every guessed address answered 404 (and the guessed sub-domains do not exist): no careers page, not a block
    assert sa.access_status(outcomes([page("https://acme.com", 404), page("https://acme.com/careers", 404),
                                      page("https://careers.acme.com", 0)])) is None
    # a careers page was read and held no jobs: that is job discovery's "no open roles", not a block
    assert sa.access_status(outcomes([page("https://acme.com/careers", 200, bytes=90_000, text_chars=4000)])) is None
    # one path refuses while another is served (greenlight.com: /jobs 403, /careers 200): the site is readable
    assert sa.access_status(outcomes([page("https://greenlight.com/careers", 200, text_chars=3000),
                                      page("https://greenlight.com/jobs", 403)])) is None
    assert sa.access_status({}) is None and sa.access_status(None) is None


def test_a_site_block_outranks_a_throttled_board_and_both_are_listed():
    result = sa.access_status(outcomes(
        [page("https://bluefin.com", 403)],
        [{"step": "cited_lead", "provider": "rippling", "token": "b", "result": "unreachable", "statuses": [429]}]))
    assert result["status"] == sa.BLOCKED_403
    assert [s["status"] for s in result["sources"]] == [sa.BLOCKED_403, sa.RATE_LIMITED]


# --- vendors and boards seen but not confirmed ----------------------------------------------------------

def test_an_unsupported_vendor_is_read_from_the_stored_hint_or_from_the_scripts_an_older_record_kept():
    stored = outcomes([page("https://riskonnect.com/company/careers/", 200)],
                      ats_vendor_hint={"vendor": "ADP", "host": "workforcenow.adp.com", "page": "https://r.com"})
    assert sa.vendor_hint(stored)["vendor"] == "ADP"
    # codoxo.com's record, from before TriNet Hire was a known vendor: only its script host was kept
    older = outcomes([page("https://www.codoxo.com/careers/", 200, script_hosts=["googletagmanager.com", "app.trinethire.com"])])
    # TriNet Hire boards are read now, and a record that kept only the host cannot say whether the page carried one:
    # the hint is marked readable, so the company is offered for a re-check (``redetect --scope adapter_available``).
    assert sa.vendor_hint(older) == {"vendor": "TriNet Hire", "host": "app.trinethire.com",
                                     "page": "https://www.codoxo.com/careers/", "readable": True}
    assert sa.vendor_hint(older, ats_provider="greenhouse") is None          # a company with an ATS has no "hint"
    assert sa.vendor_hint(outcomes([page("https://x.com", 200, script_hosts=["cdn.jsdelivr.net"])])) is None


def test_a_cited_board_that_listed_openings_is_a_candidate_on_an_older_record_too():
    attempts = [{"step": "cited_lead", "provider": "rippling", "token": "bark-technologies-inc", "result": "board"},
                {"step": "cited_lead_fetch", "provider": "rippling", "token": "bark-technologies-inc",
                 "result": "read", "count": 4}]
    assert sa.board_candidate(outcomes(attempts=attempts)) == {
        "provider": "rippling", "token": "bark-technologies-inc", "detected_by": "cited_lead",
        "state": "cited_unproven", "listed": 4}
    assert sa.board_candidate(outcomes(attempts=attempts), ats_provider="rippling") is None
    stored = {"provider": "lever", "token": "greenlight", "state": "unproven_openings"}
    assert sa.board_candidate(outcomes(ats_candidate=stored)) == stored


# --- the audit ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,row,category,fix", [
    ("blocked", {"research_outcomes": outcomes([page("https://bark.us", 403), page("https://bark.us/careers", 403)])},
     sa.BLOCKED_403, "access"),
    ("throttled", {"research_outcomes": outcomes([page("https://c.com", 200, text_chars=900)], [
        {"step": "careers_page", "provider": "workday", "token": "t", "result": "unreachable", "statuses": [429]}])},
     sa.RATE_LIMITED, "later"),
    ("script shell", {"research_outcomes": outcomes([page("https://t.ai", 200, js_shell=True)])}, sa.JS_REQUIRED, "redetect"),
    ("vendor", {"research_outcomes": outcomes([page("https://o.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "TriNet Hire", "host": "hire.trinethire.com"}])])}, "unsupported_vendor", "adapter"),
    ("adp, an older record", {"research_outcomes": outcomes([page("https://o.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "ADP", "host": "workforcenow.adp.com"}])])}, "adapter_available", "redetect"),
    ("adp, another host", {"research_outcomes": outcomes([page("https://o.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "ADP", "host": "myjobs.adp.com", "url": "https://myjobs.adp.com/acme/cx/job-listing"}])])},
     "unsupported_vendor", "adapter"),
    ("unproven", {"research_outcomes": outcomes([page("https://g.com/careers", 200, text_chars=900)], ats_candidate={
        "provider": "lever", "token": "g", "state": "unproven_openings"})}, "unproven_board", "review"),
    ("nothing identified", {"research_outcomes": outcomes([page("https://q.com/careers", 200, text_chars=9000)])},
     "no_ats_found", "review"),
    ("no careers page", {"research_outcomes": {**outcomes([page("https://x.com", 404)]),
                                              "_job_discovery": {"causes": ["no_careers_page"]}}}, "no_careers_page", "none"),
    ("old run", {"research_outcomes": {}}, "no_evidence_recorded", "redetect"),
    ("board read, roles unconfirmed", {"ats_provider": "workable", "research_outcomes": {
        **outcomes([page("https://k.com/careers", 200, text_chars=900)]), "_job_discovery": {"research_claims": 2}}},
     "board_read_roles_unconfirmed", "none"),
])
def test_every_unknown_company_lands_in_one_category_with_a_way_forward(name, row, category, fix):
    result = sa.audit(row)
    assert result["category"] == category and result["fix"] == fix, name


def test_a_blocked_company_with_an_unproven_board_keeps_both_findings():
    row = {"research_outcomes": outcomes([page("https://bluefin.com", 403), page("https://bluefin.com/careers", 403)],
                                         ats_candidate={"provider": "rippling", "token": "b", "state": "unproven_openings"})}
    result = sa.audit(row)
    assert result["category"] == sa.BLOCKED_403 and result["also"] == ["unproven_board"]


# --- a host that only refuses is not asked again -------------------------------------------------------------

def blocked_web():
    return Web(default=(403, ""))


def host_requests(web, host):
    return [u for u in web.requested if u.split("/")[2] == host]


def test_two_refusals_from_a_host_that_never_answered_stop_the_rest_of_the_paths_being_asked():
    web = blocked_web()
    with diagnostics.recording() as log:
        found = run(ats.detect(web, "bark.us", name="Bark"))
    assert found is None
    asked = host_requests(web, "bark.us")
    # the home page (read once more by the alias lookup before the scan) and one careers path, not all seven
    assert set(asked) == {"https://bark.us", "https://bark.us/careers"}
    skipped = [p for p in log.pages if p.get("skipped")]
    assert len(skipped) == len(ats.CAREERS_PATHS) - 2                 # the rest are kept, with the status that stopped them
    assert all(p["status"] == 403 and p["skipped"] == "host_blocked" for p in skipped)
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    blocked = record["blocked_hosts"]["bark.us"]
    assert (blocked["status"], blocked["skipped"]) == (403, len(skipped))
    assert blocked["at"].endswith("Z")                                    # when it was refused: a later retry waits for it
    shown = sa.access_status({diagnostics.KEY: record})
    assert shown["status"] == sa.BLOCKED_403 and shown["requests_skipped"] == len(skipped)


def test_a_host_that_has_answered_a_page_is_never_stopped_by_a_path_that_refuses():
    pages = {"https://greenlight.com/careers": (200, "<html>Join us</html>"), "https://greenlight.com/jobs": (403, ""),
             "https://greenlight.com/about/careers": (403, ""), "https://greenlight.com/company/careers": (403, "")}
    web = Web(pages=pages)
    with diagnostics.recording():
        run(ats.detect(web, "greenlight.com", name="Greenlight"))
    assert {"https://greenlight.com/jobs", "https://greenlight.com/about/careers",
            "https://greenlight.com/company/careers", "https://greenlight.com/join-us"} <= set(web.requested)


def test_one_throttle_stops_asking_that_host_for_the_run_and_is_never_a_permanent_verdict():
    web = Web(pages={"https://acme.com": (429, "")})
    with diagnostics.recording() as log:
        run(ats.detect(web, "acme.com", name="Acme"))
        assert diagnostics.host_blocked("https://acme.com/anything") == 429
    assert set(host_requests(web, "acme.com")) == {"https://acme.com"}      # no path after the throttle
    assert diagnostics.host_blocked("https://acme.com/anything") is None      # outside a run nothing is held back
    assert sa.access_status({diagnostics.KEY: diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})}
                            )["status"] == sa.RATE_LIMITED


def test_job_discovery_does_not_ask_a_host_detection_found_blocked_and_still_reports_it_unreadable():
    web = blocked_web()
    co = company("bark.us", "Bark")
    with diagnostics.recording() as log:
        run(ats.detect(web, "bark.us", name="Bark"))
        after_detection = len(host_requests(web, "bark.us"))
        result = run(discover_jobs(web, co, None))
    # The only request job discovery adds is the identity (alias) lookup of the home page; it scans no careers page.
    assert len(host_requests(web, "bark.us")) - after_detection <= 1
    assert set(host_requests(web, "bark.us")) == {"https://bark.us", "https://bark.us/careers"}
    assert result.ledger["outcome"] == "incomplete_sources_inaccessible"      # unreadable, never "no open roles"
    assert result.ledger["inaccessible"] >= 1 and co.hiring_signal != "none"


# --- what a page shows, recorded for the next time ------------------------------------------------------------

def test_page_signals_tell_a_script_shell_a_bot_wall_and_a_real_page_apart():
    shell = diagnostics.page_signals("https://t.ai", 200, '<html><body><div id="root"></div><script src="/app.js"></script></body></html>')
    assert shell["js_shell"] is True and shell["text_chars"] == 0 and shell["block_page"] is None
    wall = diagnostics.page_signals("https://t.ai", 200, "<html><title>Access Denied</title><body>Access Denied</body></html>")
    assert wall["block_page"] is True and wall["js_shell"] is None
    real = diagnostics.page_signals("https://t.ai", 200, "<html><body><h1>Careers</h1><p>" + "We build things. " * 40 + "</p><script src=a.js></script></body></html>")
    assert real["js_shell"] is None and real["block_page"] is None and real["text_chars"] > 500
    refused = diagnostics.page_signals("https://t.ai", 403, "")
    assert refused["js_shell"] is None and refused["text_chars"] is None


def test_a_vendor_address_written_into_a_script_keeps_its_full_address_for_review():
    body = '<script>var u = "https:\\/\\/workforcenow.adp.com\\/mascsr\\/default\\/recruitment.html?cid=abc-123&ccId=9";</script>'
    assert diagnostics.vendor_hints(body) == [{"vendor": "ADP", "host": "workforcenow.adp.com"}]    # shape unchanged
    [hint] = diagnostics.vendor_hints(body, with_url=True)
    assert hint["url"] == "https://workforcenow.adp.com/mascsr/default/recruitment.html?cid=abc-123&ccId=9"
    assert diagnostics.vendor_hints("<p>We use workforcenow.adp.com and https only in prose</p>") == []


@pytest.mark.parametrize("html,vendor", [
    ('<a href="https://myjobs.adp.com/acme/cx/job-listing">Jobs</a>', "ADP"),
    ('<script src="https://app.trinethire.com/embed.js"></script>', "TriNet Hire"),
    ('<iframe src="https://acme.jobscore.com/jobs/acme"></iframe>', "JobScore"),
    ('<a href="https://hire.trakstar.com/jobs/fk1">Jobs</a>', "Trakstar Hire"),
    ('<a href="https://acme.freshteam.com/jobs">Jobs</a>', "Freshteam"),
    # A Gem board address is read now (``ats.gem``); Gem's host with no board in it is still only a vendor.
    ('<a href="https://jobs.gem.com/">Jobs</a>', "Gem"),
])
def test_more_recurring_vendors_are_named_by_an_address_the_page_carries(html, vendor):
    assert [h["vendor"] for h in diagnostics.vendor_hints(html)] == [vendor]


def test_a_named_vendor_is_still_never_a_supported_ats():
    """Naming a vendor is detection only: none of these has an adapter, so none can be an ATS or yield a job."""
    supported = set(ats.ADAPTERS)
    for name, _ in diagnostics.UNSUPPORTED_VENDORS:
        if name in ("ADP", "Gem", "JazzHR"):
            continue            # read at their board addresses only; a hint is any other address of theirs
            # (``test_adp_is_only_a_vendor_hint_where_it_is_not_read``, ``test_vendor_hints_skip_only_boards_research_reads``)
        assert name.lower().replace(" ", "") not in supported


def test_adp_is_only_a_vendor_hint_where_it_is_not_read():
    read = '<a href="https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d">Jobs</a>'
    cloud = '<a href="https://workforcenow.cloud.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d">Jobs</a>'
    no_id = '<a href="https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html">Jobs</a>'
    myjobs = '<a href="https://myjobs.adp.com/acme/cx/job-listing">Jobs</a>'
    assert diagnostics.vendor_hints(read) == []
    assert [h["vendor"] for h in diagnostics.vendor_hints(no_id)] == ["ADP"]
    assert [h["vendor"] for h in diagnostics.vendor_hints(myjobs)] == ["ADP"]
    assert [h["vendor"] for h in diagnostics.vendor_hints(cloud)] == ["ADP"]       # another host: not confirmed, not read


# --- careers pages found from a page already read ---------------------------------------------------------------

def test_the_link_a_page_labels_careers_is_followed_wherever_it_points_on_the_companys_own_site():
    body = ('<footer><a href="/about-us/work-here">Careers</a> <a href="https://careers.acme.com/en">Join our team</a>'
            '<a href="https://www.linkedin.com/company/acme/jobs">Careers</a><a href="mailto:jobs@acme.com">Jobs</a>'
            '<a href="/blog/hiring-tips">Blog</a><a href="#top">Jobs</a></footer>')
    found = ats._candidate_subpages("https://acme.com", body)
    assert found == ["https://acme.com/about-us/work-here", "https://careers.acme.com/en"]


def test_a_careers_link_to_a_path_already_scanned_is_not_followed_a_second_time():
    body = '<a href="/careers">Careers</a><a href="https://www.acme.com/jobs/">Jobs</a><a href="/company/people-team">Careers</a>'
    assert ats._candidate_subpages("https://acme.com", body) == ["https://acme.com/company/people-team"]


def test_a_listing_page_link_still_comes_before_a_labelled_careers_link_and_the_cap_still_holds():
    body = ('<a href="/careers/open-positions/">See roles</a><a href="/x/jobs">Jobs</a>'
            + "".join(f'<a href="/team{i}/careers">Careers</a>' for i in range(5)))
    found = ats._candidate_subpages("https://acme.com", body)
    assert found[0] == "https://acme.com/careers/open-positions/" and len(found) == ats.MAX_SUBPAGES


def test_a_careers_page_that_is_only_linked_from_the_home_page_is_read_for_its_board():
    web = Web(pages={
        "https://acme.com": (200, '<html><a href="/about-us/work-here">Careers</a></html>'),
        "https://acme.com/about-us/work-here": (200, '<html><a href="https://jobs.lever.co/acme">Open roles</a></html>'),
        "https://api.lever.co/v0/postings/acme?mode=json": (200, "[]"),
    }, jsons={"https://api.lever.co/v0/postings/acme?mode=json": (200, [])})
    with diagnostics.recording() as log:
        run(ats.detect(web, "acme.com", name="Acme"))
    assert "https://acme.com/about-us/work-here" in web.requested
    assert any(p["url"] == "https://acme.com/about-us/work-here" and p["status"] == 200 for p in log.pages)


# --- the company page gets the status from the stored record, and nothing is written ------------------------

def test_company_detail_explains_a_blocked_company_from_its_stored_record(monkeypatch):
    from fastapi.testclient import TestClient
    from csg import api, db
    from csg.models import Company

    class Conn:
        def close(self):
            pass

    stored = outcomes([page("https://bark.us", 403), page("https://bark.us/careers", 403)] + GUESSED, attempts=[
        {"step": "cited_lead", "provider": "rippling", "token": "bark-technologies-inc", "result": "board"},
        {"step": "cited_lead_fetch", "provider": "rippling", "token": "bark-technologies-inc", "result": "read", "count": 4}])
    written = []
    monkeypatch.setattr(db, "connect", lambda: Conn())
    monkeypatch.setattr(db, "get_company", lambda c, d: Company(domain="bark.us", name="Bark", research_outcomes=stored))
    monkeypatch.setattr(db, "get_scores", lambda c, r: [])
    monkeypatch.setattr(db, "get_postings", lambda c, d: [])
    monkeypatch.setattr(db, "get_validated_postings", lambda c, d, run_id=None: [])
    monkeypatch.setattr(db, "get_qualification", lambda c, d, r: None)
    monkeypatch.setattr(db, "get_qualification_attempt", lambda c, d, r: None)
    monkeypatch.setattr(db, "get_contacts", lambda c, d: [])
    monkeypatch.setattr(db, "latest_research_assessment", lambda c, d: None)
    monkeypatch.setattr(db, "upsert_company", lambda *a, **k: written.append("upsert_company"))

    with TestClient(api.app) as client:
        response = client.get("/runs/t1/companies/bark.us")

    assert response.status_code == 200
    status = response.json()["job_source_status"]
    assert status["access"]["status"] == "blocked_403" and status["access"]["url"] == "https://bark.us"
    assert status["candidate"]["state"] == "cited_unproven" and status["candidate"]["provider"] == "rippling"
    assert status["vendor"] is None
    assert written == []                                            # read-time only: no record was rewritten


# --- a script shell the pipeline could, or could not, open in a browser -------------------------------------------

def _shell(**record):
    return outcomes([page("https://truststamp.ai", 200, js_shell=True, text_chars=0)], **record)


def test_a_script_shell_a_browser_opened_is_no_longer_javascript_required():
    drawn = _shell(renders=[{"url": "https://truststamp.ai", "state": "rendered", "why": "script_drawn", "chars": 40000}])
    assert sa.access_status(drawn) is None                       # it was read: what it showed is in the record
    assert sa.audit({"research_outcomes": drawn})["category"] == "no_ats_found"


@pytest.mark.parametrize("renders,expected", [
    ([], "No browser opened it"),
    ([{"url": "https://truststamp.ai", "state": "disabled", "why": "script_drawn"}], "No browser opened it"),
    ([{"url": "https://truststamp.ai", "state": "robots_disallow", "why": "script_drawn"}], "robots.txt"),
    ([{"url": "https://truststamp.ai", "state": "unavailable", "why": "script_drawn", "detail": "executable does not exist"}],
     "executable does not exist"),
    ([{"url": "https://truststamp.ai", "state": "timeout", "why": "script_drawn"}], "timeout"),
])
def test_javascript_required_says_whether_a_browser_was_tried_and_what_stopped_it(renders, expected):
    result = sa.access_status(_shell(renders=renders))
    assert result["status"] == sa.JS_REQUIRED and expected in result["reason"]


def test_a_refusal_page_names_the_service_in_front_of_the_site_and_when_to_look_again():
    pages = [page("https://bark.us", 403, protection="Cloudflare"), page("https://bark.us/careers", 403, protection="Cloudflare")]
    result = sa.access_status(outcomes(pages, blocked_hosts={"bark.us": {"status": 403, "skipped": 4, "at": "2026-12-14T10:00:00Z"}}))
    assert result["protection"] == "Cloudflare" and "Cloudflare" in result["reason"]
    assert result["retry_after"] == "2026-12-17T10:00:00Z"        # 72 hours after the refusal
    assert "2026-12-17T10:00:00Z" in result["next_step"]
    throttled = sa.access_status(outcomes([page("https://c.com/careers", 429)],
                                          blocked_hosts={"c.com": {"status": 429, "skipped": 0, "at": "2026-12-14T10:00:00Z"}}))
    assert throttled["retry_after"] == "2026-12-14T11:00:00Z"


def test_a_page_that_linked_several_boards_of_one_vendor_shows_them_as_unconfirmed_not_as_an_ats():
    record = outcomes([page("https://acme.com/careers", 200, text_chars=900)], ambiguous_boards=[
        {"provider": "adp", "boards": ["a" * 8 + "-0000-4000-8000-000000000001", "b" * 8 + "-0000-4000-8000-000000000002"],
         "page": "https://acme.com/careers"}])
    candidate = sa.board_candidate(record)
    assert candidate["state"] == "ambiguous" and candidate["provider"] == "adp" and len(candidate["boards"]) == 2
    assert sa.audit({"research_outcomes": record})["category"] == "unproven_board"
    assert sa.board_candidate(record, "greenhouse") is None


def test_adp_workforce_now_is_readable_now_so_an_older_record_is_to_be_re_detected_not_waiting_for_an_adapter():
    older = outcomes([page("https://o.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "ADP", "host": "workforcenow.adp.com"}])])
    assert sa.audit({"research_outcomes": older})["category"] == "adapter_available"
    assert sa.CATEGORIES["adapter_available"][1] == "redetect"
