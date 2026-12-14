"""ADP Workforce Now career-center boards (``workforcenow.adp.com``).

The response shape below was captured on 2026-12-15 from a live public board that a company's own
careers page linked (6 openings; an unknown ``cid`` answered 404). Only the board id and the wording of
the descriptions are replaced. Nothing here claims more than that capture showed: no per-opening page
address, no ``ccId`` selector, and no ``workforcenow.cloud.adp.com`` / ``myjobs.adp.com`` host.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import ats
from csg.ats import adp, diagnostics
from csg.job_display import posting_source_label, posting_url_kind
from csg.jobs_discovery import discover_jobs
from jobweb import Web, company

CID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OTHER_CID = "ffffffff-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
LINK = f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={CID}"
LIST = "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"


def run(coro):
    return asyncio.run(coro)


def list_url(cid=CID, top=50, skip=0):
    return f"{LIST}?cid={cid}&lang=en_US&locale=en_US&$top={top}&$skip={skip}"


def detail_url(item, cid=CID):
    return f"{LIST}/{item}?cid={cid}&lang=en_US&locale=en_US"


def requisition(item, title, shown, city="", state="", level="Full Time", external="573957", posted="2026-12-05T01:04:00"):
    """One ``jobRequisitions`` entry as the board returns it."""
    job = {
        "itemID": item, "postingInstructions": [], "links": [], "clientRequisitionID": "1156",
        "customFieldGroup": {
            "dateFields": [{"dateValue": "2026-12-04T14:34Z", "nameCode": {"codeValue": "PostingDate"}}],
            "stringFields": [{"nameCode": {"codeValue": "ExternalJobID"}, "stringValue": external},
                             {"nameCode": {"codeValue": "CareerCenterRefId"}}]},
        "organizationalUnits": [], "postDate": posted,
        "requisitionLocations": [{"address": {"cityName": city, "countrySubdivisionLevel1": {"codeValue": state}},
                                  "aliasNames": [], "nameCode": {"shortName": shown}}],
        "requisitionTitle": title, "screeningRequirements": [], "sponsoredVisaTypeCodes": [],
    }
    if level:
        job["workLevelCode"] = {"shortName": level}
    return job


JOBS = [
    requisition("9201325680676_1", "Senior Client Success Manager", "Remote, Atlanta, GA, US", "Atlanta", "GA"),
    requisition("9201315301553_30", "Onboarding Project Manager II - EMEA", "Europe", level=None, external="573001"),
    requisition("9201293425711_1", "Technical Delivery Engineer", " Remote, Atlanta, GA, US", "Atlanta", "GA", external="572100"),
]
BOARD = {"jobRequisitions": JOBS, "meta": {"startSequence": 0, "totalNumber": 3, "links": []}}


def board_web(**extra):
    jsons = {list_url(top=1): (200, {"jobRequisitions": JOBS[:1], "meta": {"totalNumber": 3}}),
             list_url(): (200, BOARD),
             detail_url("9201325680676_1"): (200, {**JOBS[0], "requisitionDescription": "<div><p>Own the <b>customer</b> journey.</p></div>"}),
             **extra}
    return Web(pages={"https://acme.com/careers": (200, f'<a class="cta" href="{LINK}" target="_blank">Current Openings</a>')},
               jsons=jsons)


# --------------------------------------------------------------------------
# reading a board
# --------------------------------------------------------------------------

def test_links_read_one_board_per_cid_from_the_recruitment_page_address():
    page = (f'<a href="{LINK}">Openings</a> <a href="{LINK.upper().replace("HTTPS", "https")}">again</a>'
            f'<a href="https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?lang=en_US&amp;cid={OTHER_CID}">x</a>'
            f'<a href="https://workforcenow.cloud.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={CID}">cloud</a>'
            '<a href="https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html">no board</a>')
    assert adp.links(page) == [CID, OTHER_CID]
    assert adp.links("") == []


def test_a_board_that_answers_with_a_list_is_a_board_and_anything_else_is_not():
    assert run(adp.verify(board_web(), CID)) is True
    assert run(adp.verify(Web(), CID)) is False                                   # an unknown cid answers 404
    assert run(adp.verify(Web(jsons={list_url(top=1): (200, {"error": "x"})}), CID)) is False
    assert run(adp.verify(Web(jsons={list_url(top=1): (403, None)}), CID)) is False
    web = board_web()
    assert run(adp.verify(web, "not-a-guid")) is False and web.requested == []     # nothing is asked for a bad token


def test_the_openings_keep_the_boards_own_titles_places_and_dates():
    web = board_web()
    postings = run(adp.fetch(web, "acme.com", CID))

    assert [p.title for p in postings] == [j["requisitionTitle"] for j in JOBS]
    first, second, third = postings
    assert (first.ats_provider, first.external_id) == ("adp", "9201325680676_1")
    assert first.location == "Remote, Atlanta, GA, US" and second.location == "Europe"
    assert first.employment_type == "Full Time" and second.employment_type is None
    assert first.posted_at is not None and first.posted_at.year == 2026
    assert third.location == "Remote, Atlanta, GA, US"                            # the board pads some names with a space
    assert first.description == "Own the customer journey."                       # a description read from the detail record
    assert second.description == ""                                               # no detail answer: nothing invented
    assert first.raw["ExternalJobID"] == "573957" and first.raw["clientRequisitionID"] == "1156"
    assert "requisitionDescription" not in first.raw
    # The only address known is the board's: it is a listing, never an opening's own page.
    assert {p.url for p in postings} == {LINK}
    assert postings.reported_total == 3 and postings.listed == 3 and postings.complete


def test_a_board_larger_than_one_page_is_read_page_by_page(monkeypatch):
    monkeypatch.setattr(adp, "PAGE_LIMIT", 2)
    web = board_web(**{
        list_url(top=2, skip=0): (200, {"jobRequisitions": JOBS[:2], "meta": {"totalNumber": 3}}),
        list_url(top=2, skip=2): (200, {"jobRequisitions": JOBS[2:], "meta": {"totalNumber": 3}})})
    postings = run(adp.fetch(web, "acme.com", CID))
    assert len(postings) == 3 and postings.complete
    assert [u for u in web.requested if "$skip" in u] == [list_url(top=2, skip=0), list_url(top=2, skip=2)]


def test_a_board_that_stops_answering_part_way_is_reported_as_incomplete(monkeypatch):
    monkeypatch.setattr(adp, "PAGE_LIMIT", 2)
    web = board_web(**{list_url(top=2, skip=0): (200, {"jobRequisitions": JOBS[:2], "meta": {"totalNumber": 3}}),
                       list_url(top=2, skip=2): (429, None)})
    postings = run(adp.fetch(web, "acme.com", CID))
    assert len(postings) == 2 and postings.reported_total == 3 and not postings.complete


def test_detail_reads_are_capped_and_a_missing_detail_keeps_the_opening(monkeypatch):
    monkeypatch.setattr(adp, "MAX_DETAIL_FETCHES", 1)
    web = board_web()
    postings = run(adp.fetch(web, "acme.com", CID))
    assert len(postings) == 3
    assert sum("/job-requisitions/" in u for u in web.requested) == 1


def test_entries_without_an_id_or_title_are_not_openings():
    broken = {"jobRequisitions": [{"requisitionTitle": "No id"}, {"itemID": "1"}, JOBS[0]], "meta": {"totalNumber": 3}}
    postings = run(adp.fetch(board_web(**{list_url(): (200, broken)}), "acme.com", CID))
    assert [p.title for p in postings] == ["Senior Client Success Manager"]


def test_an_unreadable_board_gives_no_openings():
    assert list(run(adp.fetch(Web(), "acme.com", CID))) == []
    assert list(run(adp.fetch(Web(), "acme.com", "nonsense"))) == []


# --------------------------------------------------------------------------
# whose board it is
# --------------------------------------------------------------------------

def test_the_board_the_companys_own_careers_page_links_is_detected_and_counted():
    web = board_web()
    co = company("acme.com", "Acme")
    found = run(ats.detect_for_company(web, co))
    assert found == ("adp", CID, "careers_page", "https://acme.com/careers")

    result = run(discover_jobs(web, co, found))
    assert result.outcome == "verified_ats" and result.hiring_signal == "confirmed"
    assert result.ats_provider == "adp" and result.method == "ats"
    assert len(result.postings) == 3 and result.unverified == 0
    posting = result.postings[0]
    assert posting.source == "ats" and posting.raw["_csg_validation"]["board_identity"] == "linked_from_company_site"
    assert (posting_source_label(posting), posting_url_kind(posting)) == ("ADP Workforce Now", "listing")


def test_a_page_that_links_two_boards_proves_neither_and_says_so():
    page = f'<a href="{LINK}">One</a> <a href="{LINK.replace(CID, OTHER_CID)}">Two</a>'
    web = Web(pages={"https://acme.com/careers": (200, page)},
              jsons={list_url(top=1): (200, BOARD), list_url(cid=OTHER_CID, top=1): (200, BOARD)})
    with diagnostics.recording() as log:
        found = run(ats.detect(web, "acme.com", "Acme"))
    assert found is None
    assert log.ambiguous == [{"provider": "adp", "boards": [CID, OTHER_CID], "page": "https://acme.com/careers"}]
    record = diagnostics.summarize(log, ats_result=None, recorded_provider=None, ledger={})
    assert record["ambiguous_boards"][0]["boards"] == [CID, OTHER_CID]


def test_a_linked_board_that_does_not_answer_is_not_a_board():
    web = Web(pages={"https://acme.com/careers": (200, f'<a href="{LINK}">Openings</a>')})
    assert run(ats.detect(web, "acme.com", "Acme")) is None


def test_a_board_only_a_research_source_or_a_guess_names_is_never_accepted():
    # Research cited it, but no page of the company's own links it, and a cid names no company.
    web = board_web()
    web.pages.clear()
    co = company("acme.com", "Acme")
    assert run(ats.detect_for_company(web, co, lead_urls=[LINK])) is None
    assert run(ats._cited_board(web, "acme.com", "Acme", ("acme.com",), (("adp", CID, LINK),))) is None
    assert "adp" not in ats.PROBEABLE_PROVIDERS
    assert ("adp", CID) not in ats.board_links(f'<a href="{LINK}">x</a>')          # not a lead for any other path


def test_the_provider_is_one_the_models_and_the_dashboard_names_know():
    import typing
    from csg.models import AtsProvider
    assert "adp" in typing.get_args(AtsProvider) and "adp" in ats.ADAPTERS
