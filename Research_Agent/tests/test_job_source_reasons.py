""""Unknown" is replaced by the reason the stored record gives, and only that.

The records have the shapes ``test_source_access.py`` uses (the 2026-12-14 GA run's ``_ats_detection`` records)
plus job discovery's ledger (``_job_discovery``). Each case says what the Dashboard showed before ("unknown") and
what it shows now. Nothing here reaches the network or the database.
"""

from __future__ import annotations

import pytest

from csg import source_access as sa


def page(url, status, **extra):
    return {"step": "careers_scan", "url": url, "status": status, "bytes": 0 if status != 200 else 200_000, **extra}


def detection(pages=(), attempts=(), **record):
    return {"version": 1, "pages": list(pages), "attempts": list(attempts), **record}


def outcomes(pages=(), attempts=(), ledger=None, **record):
    found = {"_ats_detection": detection(pages, attempts, **record)}
    if ledger is not None:
        found["_job_discovery"] = ledger
    return found


READ = page("https://acme.com/careers", 200, text_chars=9000)
GUESSED = [page("https://careers.acme.com", 0), page("https://jobs.acme.com", 0)]


def ats(found, provider=None, signal="unknown"):
    return sa.explain(found, provider, signal)["ats"]


def jobs(found, provider=None, signal="unknown"):
    return sa.explain(found, provider, signal)["jobs"]


# --- why no ATS is recorded -----------------------------------------------------------------------------------

@pytest.mark.parametrize("name,found,code,label,url,http", [
    ("careers pages refused", outcomes([page("https://acme.com", 403), page("https://acme.com/careers", 403)] + GUESSED),
     sa.BLOCKED_403, "Careers page blocked (403)", "https://acme.com", 403),
    ("board refused", outcomes([READ], [{"step": "careers_page", "provider": "lever", "token": "acme",
                                         "result": "unreachable", "statuses": [403],
                                         "address": "https://jobs.lever.co/acme"}]),
     sa.BLOCKED_403, "Job board blocked (403)", "https://jobs.lever.co/acme", 403),
    ("throttled", outcomes([page("https://acme.com/careers", 429)]),
     sa.RATE_LIMITED, "Rate limited (429)", "https://acme.com/careers", 429),
    ("script shell", outcomes([page("https://acme.com/careers", 200, js_shell=True, text_chars=0)]),
     sa.JS_REQUIRED, "JavaScript required", "https://acme.com/careers", 200),
    ("bot check", outcomes([page("https://acme.com/careers", 200, block_page=True)]),
     sa.ACCESS_DENIED, "Access denied", "https://acme.com/careers", None),
    ("site down", outcomes([page("https://acme.com/careers", 503)]),
     sa.UNAVAILABLE, "Source unavailable", "https://acme.com/careers", 503),
    ("unsupported vendor", outcomes([page("https://acme.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "TriNet Hire", "host": "hire.trinethire.com"}])]),
     sa.UNSUPPORTED_ATS, "Unsupported ATS provider (TriNet Hire)", "https://acme.com/careers", None),
    ("unconfirmed board", outcomes([READ], ats_candidate={"provider": "lever", "token": "acme",
                                                          "state": "unproven_openings", "listed": 7}),
     sa.BOARD_UNCONFIRMED, "ATS board ownership unconfirmed (Lever)", None, None),
    ("no careers page", outcomes([page("https://acme.com/careers", 404), page("https://acme.com/jobs", 404)] + GUESSED),
     sa.NO_CAREERS_PAGE, "No careers page found", None, None),
    ("careers page read, nothing on it", outcomes([READ]),
     sa.ATS_NOT_IDENTIFIED, "ATS not identified", "https://acme.com/careers", 200),
    ("record from before detection kept evidence", {},
     sa.NOT_DETERMINED, "Reason not determined", None, None),
])
def test_why_no_ats_is_said_from_the_stored_record(name, found, code, label, url, http):
    reason = ats(found)
    assert (reason["code"], reason["label"], reason["url"], reason["http_status"]) == (code, label, url, http), name
    assert reason["detail"]
    assert reason["inaccessible"] is (code in sa.INACCESSIBLE)


def test_a_board_seen_but_not_shown_to_be_the_companys_is_never_called_an_ats():
    for state in ("unproven_openings", "cited_unproven", "cited_empty", "ambiguous"):
        reason = ats(outcomes([READ], ats_candidate={"provider": "rippling", "token": "acme", "state": state}))
        assert reason["code"] == sa.BOARD_UNCONFIRMED and "unconfirmed" in reason["label"]
        assert "confirmed" not in reason["label"].replace("unconfirmed", "")
        assert reason["provider"] == "rippling"


def test_a_board_that_did_not_answer_is_unavailable_with_its_status():
    reason = ats(outcomes([READ], ats_candidate={"provider": "workday", "token": "a/wd5/Site", "state": "unreachable",
                                                 "statuses": [502]}))
    assert (reason["code"], reason["http_status"]) == (sa.UNAVAILABLE, 502) and "Workday" in reason["detail"]


def test_a_readable_adp_board_on_an_older_record_is_to_be_re_checked_not_unsupported():
    reason = ats(outcomes([page("https://acme.com/careers", 200, text_chars=900, vendor_hints=[
        {"vendor": "ADP", "host": "workforcenow.adp.com"}])]))
    assert reason["code"] == sa.ATS_NOT_RECHECKED and reason["label"] == "ATS found, not yet re-checked (ADP)"


def test_the_newest_re_detection_is_what_the_reason_rests_on():
    found = outcomes([page("https://acme.com/careers", 403)])
    found["_ats_redetections"] = {"entries": [detection([READ])]}
    assert ats(found)["code"] == sa.ATS_NOT_IDENTIFIED


def test_nothing_to_explain_when_an_ats_is_recorded_or_a_role_is_confirmed():
    found = outcomes([page("https://acme.com", 403)])
    assert sa.explain(found, "greenhouse", "confirmed") == {"ats": None, "jobs": None}
    assert sa.explain(found, None, "confirmed")["jobs"] is None
    assert sa.explain(found, "greenhouse", "unknown")["ats"] is None


def test_a_record_with_no_page_read_and_nothing_refused_is_not_determined():
    assert ats(outcomes([page("https://careers.acme.com", 0)]))["code"] == sa.NOT_DETERMINED


# --- why no open role is confirmed ----------------------------------------------------------------------------

def test_a_board_read_and_empty_is_a_confirmed_no_open_positions():
    found = outcomes([READ], ledger={"outcome": "no_open_jobs_found", "hiring_signal": "none", "causes": []})
    reason = jobs(found, "greenhouse", "none")
    assert (reason["code"], reason["label"]) == (sa.NO_OPEN_POSITIONS, "No open positions found")
    assert "Greenhouse" in reason["detail"] and reason["inaccessible"] is False


def test_sources_that_answered_with_nothing_are_not_a_confirmed_zero():
    found = outcomes([READ], ledger={"outcome": "no_open_jobs_found", "hiring_signal": "unknown",
                                     "causes": ["ats_not_detected"]})
    reason = jobs(found)
    assert reason["code"] == sa.NO_OPEN_POSITIONS_UNCONFIRMED and "not confirmed" in reason["label"]


def test_an_inaccessible_source_is_never_said_as_no_jobs():
    found = outcomes([page("https://acme.com", 403), page("https://acme.com/careers", 403)],
                     ledger={"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown",
                             "causes": ["source_unreadable", "careers_pages_unreachable"]})
    reason = jobs(found)
    assert reason["label"] == "Careers page blocked (403)" and reason["inaccessible"] is True
    assert reason["url"] == "https://acme.com" and reason["http_status"] == 403


@pytest.mark.parametrize("ledger,code,label", [
    ({"outcome": "failed_technical_error", "causes": ["technical_error"]},
     sa.TECHNICAL_ERROR, "Job discovery failed (technical error)"),
    ({"outcome": "incomplete_sources_inaccessible", "causes": ["roles_unconfirmed"], "research_claims": 3},
     sa.LISTINGS_UNVERIFIED, "Job listings could not be verified"),
    ({"outcome": "incomplete_sources_inaccessible", "causes": ["no_careers_page", "web_search_not_run"]},
     sa.NO_CAREERS_PAGE, "No careers page found"),
    ({"outcome": "incomplete_sources_inaccessible", "causes": ["ats_not_detected", "web_search_not_run"]},
     sa.LISTINGS_UNVERIFIED, "Job listings could not be verified"),
    ({"outcome": "incomplete_sources_inaccessible", "causes": ["board_unproven"],
      "stages": {"ats": {"status": "unproven", "provider": "lever", "listed": 4}}},
     sa.BOARD_UNCONFIRMED, "ATS board ownership unconfirmed (Lever)"),
    ({"outcome": "incomplete_sources_inaccessible", "causes": []}, sa.NOT_DETERMINED, "Reason not determined"),
])
def test_why_no_role_is_confirmed_follows_job_discoverys_own_causes(ledger, code, label):
    reason = jobs(outcomes([READ], ledger=ledger))
    assert (reason["code"], reason["label"]) == (code, label)


def test_research_reported_roles_are_counted_in_the_reason_not_in_the_jobs():
    reason = jobs(outcomes([READ], ledger={"outcome": "incomplete_sources_inaccessible", "causes": ["roles_unconfirmed"],
                                           "research_claims": 3, "unverified": 1}))
    assert "3 reported by research" in reason["detail"] and "1 found unverified" in reason["detail"]
    assert "none is counted" in reason["detail"]


def test_a_search_that_did_not_run_is_said():
    reason = jobs(outcomes([READ], ledger={"outcome": "incomplete_sources_inaccessible",
                                           "causes": ["ats_not_detected", "web_search_not_run"]}))
    assert "web search for openings did not run" in reason["detail"]
    assert reason["url"] == "https://acme.com/careers"


def test_a_record_from_before_the_ledger_explains_from_detection_or_says_it_cannot():
    assert jobs(outcomes([page("https://acme.com/careers", 429)]))["label"] == "Rate limited (429)"
    assert jobs({})["code"] == sa.NOT_DETERMINED


# --- the company page carries the same reasons --------------------------------------------------------------

def test_source_status_carries_the_reasons_beside_what_it_already_said():
    found = outcomes([page("https://acme.com", 403)])
    status = sa.source_status(found, None, "unknown")
    assert status["access"]["status"] == sa.BLOCKED_403
    assert status["reasons"]["ats"]["label"] == "Careers page blocked (403)"
    assert status["reasons"]["jobs"]["label"] == "Careers page blocked (403)"


# --- the company list asks for three parts of the record, in batches, and never fails on them ----------------

class _Rows:
    def __init__(self, rows, projects=True):
        self.rows, self.projects, self.calls = rows, projects, []

    def select(self, table, **params):
        from csg.db import SupabaseError
        self.calls.append(params)
        if "->" in params["select"] and not self.projects:
            raise SupabaseError("cannot project")
        wanted = params["domain"][len("in.("):-1].split(",")
        found = [r for r in self.rows if r["domain"] in wanted]
        if "->" not in params["select"]:
            return [{"domain": r["domain"], "research_outcomes": r["research_outcomes"]} for r in found]
        return [{"domain": r["domain"], "det": r["research_outcomes"].get("_ats_detection"),
                 "redet": r["research_outcomes"].get("_ats_redetections"),
                 "jobs": r["research_outcomes"].get("_job_discovery")} for r in found]


@pytest.mark.parametrize("projects", [True, False])
def test_the_evidence_read_is_batched_and_falls_back_to_the_whole_record(projects):
    from csg import db
    rows = [{"domain": f"c{i}.com", "research_outcomes": {**outcomes([READ]), "other": {"big": "x" * 10}}}
            for i in range(90)]
    conn = _Rows(rows, projects)
    found = db.job_source_evidence(conn, [r["domain"] for r in rows])
    assert sorted(found) == sorted(r["domain"] for r in rows)
    assert set(found["c0.com"]) == {"_ats_detection"}                     # nothing else of the record is kept
    assert len([c for c in conn.calls if "->" in c["select"]]) == 3       # 40 + 40 + 10


def test_the_company_list_says_why_for_each_unconfirmed_row(monkeypatch):
    from fastapi.testclient import TestClient
    from csg import api, db

    class Conn:
        def close(self):
            pass

    rows = [{"domain": "blocked.com", "tier": "B", "score": 50.0, "ats_provider": None, "hiring_signal": "unknown"},
            {"domain": "hiring.com", "tier": "A", "score": 80.0, "ats_provider": "greenhouse",
             "hiring_signal": "confirmed"}]
    asked = []
    monkeypatch.setattr(db, "connect", lambda: Conn())
    monkeypatch.setattr(db, "get_scores", lambda c, r: [dict(x) for x in rows])
    monkeypatch.setattr(db, "get_run_matches", lambda c, r: [])
    monkeypatch.setattr(db, "latest_research_assessment_summaries", lambda c, d: {})

    def evidence(conn, domains):
        asked.append(list(domains))
        return {"blocked.com": outcomes([page("https://blocked.com", 403)])}
    monkeypatch.setattr(db, "job_source_evidence", evidence)

    with TestClient(api.app) as client:
        body = client.get("/runs/r1/companies").json()

    by = {r["domain"]: r for r in body}
    assert asked == [["blocked.com"]]                                     # only the rows that need a reason
    assert by["blocked.com"]["job_source_reason"]["ats"]["label"] == "Careers page blocked (403)"
    assert by["blocked.com"]["job_source_reason"]["jobs"]["http_status"] == 403
    assert by["hiring.com"]["job_source_reason"] is None


def test_the_company_list_still_loads_when_the_evidence_cannot_be_read(monkeypatch):
    from fastapi.testclient import TestClient
    from csg import api, db

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(db, "connect", lambda: Conn())
    monkeypatch.setattr(db, "get_scores", lambda c, r: [
        {"domain": "a.com", "tier": "B", "score": 50.0, "ats_provider": None, "hiring_signal": "unknown"}])
    monkeypatch.setattr(db, "get_run_matches", lambda c, r: [])
    monkeypatch.setattr(db, "latest_research_assessment_summaries", lambda c, d: {})

    def broken(conn, domains):
        raise RuntimeError("store unavailable")
    monkeypatch.setattr(db, "job_source_evidence", broken)

    with TestClient(api.app) as client:
        response = client.get("/runs/r1/companies")
    assert response.status_code == 200 and response.json()[0]["job_source_reason"] is None


# --- found by running real detection on local fixtures (verification of 2026-12-15) -------------------------------

HOME = page("https://acme.com", 200, text_chars=4000)


def test_a_careers_page_that_is_only_a_script_shell_says_javascript_required_for_both():
    shell = page("https://acme.com/careers", 200, js_shell=True, text_chars=0)
    found = outcomes([HOME, shell], ledger={"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown",
                                            "causes": ["ats_not_detected"],
                                            "stages": {"careers_page": {"status": "empty"}}})
    for reason in (ats(found), jobs(found)):
        assert (reason["code"], reason["url"], reason["http_status"]) == (sa.JS_REQUIRED, shell["url"], 200)


def test_a_home_page_alone_is_no_careers_page_not_a_readable_careers_page():
    found = outcomes([HOME, page("https://acme.com/careers", 404), page("https://acme.com/jobs", 404)] + GUESSED)
    assert ats(found)["code"] == sa.NO_CAREERS_PAGE


def test_a_careers_page_read_with_no_jobs_is_no_open_positions_not_unverified_listings():
    found = outcomes([HOME, READ], ledger={"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown",
                                           "causes": ["ats_not_detected", "web_search_not_run"],
                                           "stages": {"careers_page": {"status": "empty", "states_none": False}}})
    assert ats(found)["url"] == READ["url"]           # the careers page, not the home page
    reason = jobs(found)
    assert (reason["code"], reason["url"]) == (sa.NO_OPEN_POSITIONS_UNCONFIRMED, READ["url"])
    assert not reason["inaccessible"]


def test_unconfirmed_job_links_point_at_the_page_that_listed_them():
    found = outcomes([HOME, READ], ledger={"outcome": "incomplete_sources_inaccessible", "causes": ["roles_unconfirmed"],
                                           "unverified": 2})
    reason = jobs(found)
    assert (reason["code"], reason["url"], reason["http_status"]) == (sa.LISTINGS_UNVERIFIED, READ["url"], 200)
    research_only = jobs(outcomes([HOME, READ], ledger={"outcome": "incomplete_sources_inaccessible",
                                                        "causes": ["roles_unconfirmed"], "research_claims": 2}))
    assert research_only["url"] is None               # research claims have no page of the company's to point at


@pytest.mark.parametrize("result,code", [
    ({"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["no_careers_page"],
      "careers_page": {"status": "no_careers_page"}}, sa.NO_CAREERS_PAGE),
    ({"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["ats_not_detected"],
      "careers_page": {"status": "empty", "states_none": False}}, sa.NO_OPEN_POSITIONS_UNCONFIRMED),
    ({"outcome": "verified_no_openings", "hiring_signal": "none", "causes": [],
      "careers_page": {"status": "empty", "states_none": True}}, sa.NO_OPEN_POSITIONS),
])
def test_a_re_detection_record_is_explained_from_its_own_result(result, code):
    found = outcomes([page("https://acme.com/careers", 403)], ledger={"outcome": "incomplete_sources_inaccessible",
                                                                     "causes": ["source_unreadable"]})
    found["_ats_redetections"] = {"entries": [{**detection([HOME, READ]), "source": "redetect", "result": result}]}
    assert jobs(found, signal=result["hiring_signal"])["code"] == code


# --- a re-check that read a board: shown as what it found, never as applied or confirmed -------------------------

CID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ADP_HINT = {"vendor": "ADP", "host": "workforcenow.adp.com", "page": "https://riskonnect.com/company/careers/"}


def adp_run():
    """The shape the 2026-12-14 GA run saved for riskonnect.com: the ADP host only, no attempt, no board."""
    return outcomes([page("https://riskonnect.com/company/careers/", 200)], ats_vendor_hint=ADP_HINT,
                    board_detected=False)


def recheck(at, result, pages=None, attempts=(), **record):
    return {**detection(pages if pages is not None else [page("https://riskonnect.com/company/careers/", 200,
                                                               text_chars=3000)], attempts, **record),
            "source": "redetect", "at": at, "result": result}


def adp_read(signal="confirmed", verified=6):
    return {"outcome": "verified_ats_openings" if signal == "confirmed" else "verified_no_openings",
            "hiring_signal": signal, "method": "ats", "ats_provider": "adp", "ats_token": CID,
            "ats_detected_by": "careers_page", "careers_url": "https://riskonnect.com/company/careers/",
            "verified": verified, "causes": []}


def with_rechecks(found, *entries):
    return {**found, "_ats_redetections": {"entries": list(entries)}}


def test_a_successful_adp_re_check_shows_the_board_it_read_and_the_roles_it_verified_not_ats_not_identified():
    found = with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", adp_read(), board_detected=True,
                                             attempts=[{"step": "careers_page", "provider": "adp", "token": CID,
                                                        "result": "board"}]))
    before_recheck = sa.explain(adp_run())
    assert before_recheck["ats"]["code"] == sa.ATS_NOT_RECHECKED

    reasons = sa.explain(found, None, "unknown")
    assert reasons["ats"]["code"] == sa.ATS_FOUND_ON_RECHECK
    assert reasons["ats"]["label"] == "ATS found on re-check (ADP Workforce Now), not yet applied"
    assert reasons["ats"]["provider"] == "adp" and not reasons["ats"]["inaccessible"]
    assert reasons["ats"]["url"] == "https://riskonnect.com/company/careers/"
    assert "2026-12-15" in reasons["ats"]["detail"] and "not been applied" in reasons["ats"]["detail"]
    assert reasons["jobs"]["code"] == sa.ROLES_FOUND_ON_RECHECK
    assert "6 current roles" in reasons["jobs"]["detail"] and "none is counted yet" in reasons["jobs"]["detail"]
    assert sa.audit({"research_outcomes": found})["category"] == "found_on_recheck"
    # Nothing is said as confirmed: no label claims it, and the stored columns decide what is counted.
    assert "confirmed" not in reasons["ats"]["label"].lower() and "confirmed" not in reasons["jobs"]["label"].lower()


def test_a_re_check_that_read_an_empty_board_says_so_and_never_implies_hiring():
    found = with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", adp_read("none", 0), board_detected=True))
    reasons = sa.explain(found, None, "unknown")
    assert reasons["ats"]["code"] == sa.ATS_FOUND_ON_RECHECK
    assert reasons["jobs"]["code"] == sa.NO_OPEN_POSITIONS
    assert reasons["jobs"]["label"] == "No open positions found on re-check"
    assert "ADP Workforce Now board was read and lists no open roles" in reasons["jobs"]["detail"]


def test_a_board_found_but_no_role_verified_is_not_hiring_activity():
    result = {**adp_read("unknown", 0), "outcome": "incomplete_sources_inaccessible", "causes": ["roles_unconfirmed"]}
    reasons = sa.explain(with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", result)), None, "unknown")
    assert reasons["ats"]["code"] == sa.ATS_FOUND_ON_RECHECK
    assert reasons["jobs"]["code"] == sa.LISTINGS_UNVERIFIED
    assert reasons["jobs"]["code"] != sa.ROLES_FOUND_ON_RECHECK


@pytest.mark.parametrize("pages,result,code,http", [
    ([page("https://riskonnect.com/company/careers/", 403), page("https://riskonnect.com/careers", 403)],
     {"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["source_unreadable"]},
     sa.BLOCKED_403, 403),
    ([page("https://riskonnect.com/company/careers/", 429)],
     {"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["source_unreadable"]},
     sa.RATE_LIMITED, 429),
    ([page("https://riskonnect.com/company/careers/", 200, text_chars=3000)],
     {"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["ats_not_detected"]},
     sa.ATS_NOT_IDENTIFIED, 200),
])
def test_a_failed_re_check_shows_its_own_failure_reason(pages, result, code, http):
    found = with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", result, pages=pages))
    reason = sa.explain(found, None, "unknown")["ats"]
    assert reason["code"] == code and reason["http_status"] == http
    assert reason["code"] != sa.ATS_FOUND_ON_RECHECK


def test_an_older_re_check_never_overrides_a_newer_one_whatever_order_they_were_stored_in():
    good = recheck("2026-12-15T09:00:00Z", adp_read(), board_detected=True)
    failed = recheck("2026-12-15T12:00:00Z", {"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown",
                                              "causes": ["source_unreadable"]},
                     pages=[page("https://riskonnect.com/company/careers/", 403)])
    for entries in ((good, failed), (failed, good)):
        reasons = sa.explain(with_rechecks(adp_run(), *entries), None, "unknown")
        assert reasons["ats"]["code"] == sa.BLOCKED_403, entries[0]["at"]
        assert reasons["jobs"]["code"] != sa.ROLES_FOUND_ON_RECHECK
    # And the other way: a newer success is not hidden by an older failure.
    newer_good = {**good, "at": "2026-12-15T15:00:00Z"}
    for entries in ((failed, newer_good), (newer_good, failed)):
        assert sa.explain(with_rechecks(adp_run(), *entries))["ats"]["code"] == sa.ATS_FOUND_ON_RECHECK
    # Re-checks with no time keep their stored order (the last one stored is the newest).
    untimed = [{**good, "at": None}, {**failed, "at": None}]
    assert sa.explain(with_rechecks(adp_run(), *untimed))["ats"]["code"] == sa.BLOCKED_403


def test_without_re_check_history_the_reasons_are_unchanged():
    assert sa.explain(adp_run())["ats"]["code"] == sa.ATS_NOT_RECHECKED
    assert ats(outcomes([READ]))["code"] == sa.ATS_NOT_IDENTIFIED
    assert sa.explain({})["ats"]["code"] == sa.NOT_DETERMINED
    assert sa.audit({"research_outcomes": adp_run()})["category"] == "adapter_available"


def test_a_recorded_ats_or_a_confirmed_signal_still_needs_no_explanation_after_a_re_check():
    found = with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", adp_read(), board_detected=True))
    assert sa.explain(found, "adp", "confirmed") == {"ats": None, "jobs": None}
    assert sa.explain(found, "adp", "unknown")["ats"] is None
    # A recorded ATS keeps the audit's own reading: the re-check category is only for a company with none.
    assert sa.audit({"research_outcomes": found, "ats_provider": "adp"})["category"] != "found_on_recheck"


def test_a_re_check_that_found_only_an_unproven_board_is_still_ownership_unconfirmed():
    result = {"outcome": "incomplete_sources_inaccessible", "hiring_signal": "unknown", "causes": ["board_unproven"],
              "ats_provider": None}
    found = with_rechecks(adp_run(), recheck("2026-12-15T12:00:00Z", result, ats_candidate={
        "provider": "workable", "token": "oversight", "state": "unproven_openings", "listed": 3}))
    reasons = sa.explain(found, None, "unknown")
    assert reasons["ats"]["code"] == sa.BOARD_UNCONFIRMED
    assert reasons["jobs"]["code"] == sa.BOARD_UNCONFIRMED
