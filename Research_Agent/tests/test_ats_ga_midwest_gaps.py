"""Regression tests for the ATS and job-source gaps found in the GA Test (30) and Midwest Test (30) runs.

Each test stands for one defect the runs' stored records showed (read from the Dashboard on 2026-12-15) and a read
of the public pages confirmed. The companies here are made up and every page and board is a stand-in: nothing
reaches a company's site or a board.

* A Rippling board publishes its company name and nothing else about whose it is, and Research never read that
  name, so a cited or guessed Rippling board stayed "ownership unconfirmed" even when it carried the company's
  full name (Bluefin Payment Systems, Bark Technologies). A corporate suffix ("Bark Technologies, Inc") also
  stopped a published name from matching.
* A board whose only entry is a standing "General Application" was recorded as a board with 1 opening, and the
  Dashboard said so, while nothing was counted (Verusen on Greenhouse).
* A site that answered every careers address with "202 Accepted" and an empty page (a bot check) was explained as
  "Reason not determined" (Uptake).
* A careers page that links PrismHR's hosted hiring site was explained as "ATS not identified" (Flywheel).
* Gem's embed script (``jobs.gem.com/gem/embed``) was read as a link to Gem's own board (Ocient).
"""

from __future__ import annotations

import asyncio
import json

from csg import ats, source_access
from csg.ats import diagnostics, gem, ownership, rippling
from csg.jobs_discovery import BOARD_NO_OPENINGS, BOARD_OPENINGS_FOUND, discover_jobs
from jobweb import Web, company

RIPPLING_PAGE = "https://ats.rippling.com/{}/jobs"
GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true"
GREENHOUSE_BOARD = "https://boards-api.greenhouse.io/v1/boards/{}"


def run(coro):
    return asyncio.run(coro)


def rippling_page(token: str, company_name: str | None, titles: list[str]) -> str:
    """A Rippling board page in the shape the live ones have: the board's own record under ``apiData`` and its
    job list in the embedded query cache."""
    items = [{"id": f"id-{i}", "name": title, "url": f"https://ats.rippling.com/{token}/jobs/id-{i}",
              "department": {"name": "Sales"}, "locations": [{"name": "GA", "workplaceType": "REMOTE"}]}
             for i, title in enumerate(titles, start=1)]
    board = {"boardType": "RIPPLING", "slug": token, "title": company_name, "isTest": False,
             "boardURL": RIPPLING_PAGE.format(token)}
    if company_name is not None:
        board["companyName"] = company_name
    payload = {"props": {"pageProps": {
        "apiData": {"jobBoard": board, "jobBoardSlug": token},
        "dehydratedState": {"queries": [
            {"queryKey": ["board", token, "job-posts", True, {}], "state": {"data": {"items": items}}}]}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'


def proof(web, token, name, provider="rippling", domain="acme.com"):
    return run(ownership.proof(web, provider, token, (domain,), [name], []))


# --- Rippling: the company name the board publishes ----------------------------------------------------------

def test_rippling_reads_the_company_name_its_board_publishes():
    assert rippling.company_name(rippling_page("acme-payment-systems", "Acme Payment Systems", [])) == \
        "Acme Payment Systems"
    assert rippling.company_name(rippling_page("acme", None, [])) == ""
    assert rippling.company_name("<html>no data</html>") == ""


def test_a_rippling_board_that_publishes_the_full_company_name_is_the_companys():
    web = Web(pages={RIPPLING_PAGE.format("acme-payment-systems"):
                     (200, rippling_page("acme-payment-systems", "Acme Payment Systems", ["Account Executive"]))})
    assert proof(web, "acme-payment-systems", "Acme Payment Systems") == ownership.NAME


def test_a_corporate_suffix_on_the_published_name_does_not_stop_the_match():
    web = Web(pages={RIPPLING_PAGE.format("acme-technologies-inc"):
                     (200, rippling_page("acme-technologies-inc", "Acme Technologies, Inc", ["Sales Manager"]))})
    assert proof(web, "acme-technologies-inc", "Acme Technologies") == ownership.NAME


def test_a_one_word_or_different_published_name_proves_nothing():
    one_word = Web(pages={RIPPLING_PAGE.format("acme"): (200, rippling_page("acme", "Acme", ["Engineer"]))})
    # "Acme.AI" is two words, but the board says only "Acme": anyone can open an account called by one common word.
    assert proof(one_word, "acme", "Acme.AI") is None
    assert proof(one_word, "acme", "Acme") is None
    other = Web(pages={RIPPLING_PAGE.format("acme-payments"):
                       (200, rippling_page("acme-payments", "Acme Payments Group", ["Engineer"]))})
    assert proof(other, "acme-payments", "Acme Payment Systems") is None
    unnamed = Web(pages={RIPPLING_PAGE.format("acme-payment-systems"):
                         (200, rippling_page("acme-payment-systems", None, ["Engineer"]))})
    assert proof(unnamed, "acme-payment-systems", "Acme Payment Systems") is None


def test_workable_published_name_with_a_suffix_matches_too():
    web = Web(jsons={"https://apply.workable.com/api/v1/widget/accounts/acmelabs": (200, {"name": "Acme Labs Inc.",
                                                                                         "jobs": []}),
                     "https://apply.workable.com/api/v1/accounts/acmelabs": (200, {"name": "Acme Labs Inc."})})
    assert proof(web, "acmelabs", "Acme Labs", provider="workable") == ownership.NAME


def test_a_cited_rippling_board_that_names_the_company_is_counted():
    """The Bluefin shape: research cited the board, the company's own site refused every request, and the board
    publishes the company's full name. Its openings are the company's."""
    token = "acme-payment-systems"
    web = Web(pages={RIPPLING_PAGE.format(token):
                     (200, rippling_page(token, "Acme Payment Systems", ["Account Executive", "NOC Specialist"]))},
              default=(403, ""))
    co = company(name="Acme Payment Systems")
    result = run(discover_jobs(web, co, ("rippling", token, ats.CITED_BY, RIPPLING_PAGE.format(token))))
    assert result.hiring_signal == "confirmed"
    assert sorted(p.title for p in result.postings) == ["Account Executive", "NOC Specialist"]
    stage = result.ledger["stages"]["ats"]
    assert stage["status"] == "done" and stage["verification"]["ownership_confirmed"] is True


def test_a_guessed_rippling_board_with_a_one_word_name_stays_unconfirmed():
    """The Seamless.AI shape: the board says only "Acme", so its openings are not counted."""
    web = Web(pages={RIPPLING_PAGE.format("acme"): (200, rippling_page("acme", "Acme", ["Engineer", "Seller"]))})
    co = company(name="Acme.AI", domain="acme.ai")
    result = run(discover_jobs(web, co, ("rippling", "acme", "token_probe", None)))
    assert result.hiring_signal != "confirmed" and not [p for p in result.postings if p.source == "ats"
                                                          and p.validation.get("ownership") == "verified"]
    assert result.ledger["stages"]["ats"]["status"] == "unproven"


# --- a board whose only entry is a standing application --------------------------------------------------------

def greenhouse_jobs(*titles):
    return 200, {"jobs": [{"id": i, "title": title, "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{i}",
                           "location": {"name": "Remote US"}, "updated_at": "2026-12-01T10:00:00-05:00"}
                          for i, title in enumerate(titles, start=1)], "meta": {"total": len(titles)}}


def test_a_linked_board_listing_only_a_general_application_lists_no_vacancy():
    web = Web(jsons={GREENHOUSE_API.format("acme"): greenhouse_jobs("General Application")})
    result = run(discover_jobs(web, company(), ("greenhouse", "acme", "careers_page", "https://acme.com/careers")))
    check = result.ledger["stages"]["ats"]["verification"]
    assert check["state"] == BOARD_NO_OPENINGS and check["openings"] == 0 and check["standing_entries"] == 1
    assert any("general-application" in note for note in (result.notes or "").split("; "))
    said = source_access._board_read(result.ledger, "greenhouse")
    assert "lists no vacancy, only 1 general-application or talent-pool entry" in said
    assert "1 opening" not in said


def test_a_board_with_real_openings_and_a_talent_pool_counts_only_the_openings():
    web = Web(jsons={GREENHOUSE_API.format("acme"): greenhouse_jobs("Staff Engineer", "Join our Talent Community",
                                                                    "Account Executive")})
    result = run(discover_jobs(web, company(), ("greenhouse", "acme", "careers_page", "https://acme.com/careers")))
    check = result.ledger["stages"]["ats"]["verification"]
    assert check["state"] == BOARD_OPENINGS_FOUND and check["openings"] == 2 and check["standing_entries"] == 1
    assert result.hiring_signal == "confirmed"


def test_a_plain_board_is_unchanged():
    web = Web(jsons={GREENHOUSE_API.format("acme"): greenhouse_jobs("Staff Engineer")})
    result = run(discover_jobs(web, company(), ("greenhouse", "acme", "careers_page", "https://acme.com/careers")))
    check = result.ledger["stages"]["ats"]["verification"]
    assert check["state"] == BOARD_OPENINGS_FOUND and check["openings"] == 1 and "standing_entries" not in check


# --- 202 with an empty page: a bot check ----------------------------------------------------------------------

def page(url, status, size=0):
    return {"step": "careers_scan", "url": url, "status": status, "bytes": size}


def test_a_site_answering_every_careers_address_with_an_empty_202_is_access_denied():
    pages = [page(f"https://acme.com{path}", 202) for path in ("", "/careers", "/careers/", "/jobs")]
    pages += [page("https://careers.acme.com", 0), page("https://jobs.acme.com", 0)]
    outcomes = {diagnostics.KEY: {"version": 1, "pages": pages, "attempts": []}}
    found = source_access.access_status(outcomes)
    assert found["status"] == source_access.ACCESS_DENIED and found["http_status"] == 202
    assert "202" in found["reason"] and found["url"] == "https://acme.com"
    reasons = source_access.explain(outcomes, None, None)
    assert reasons["ats"]["code"] == source_access.ACCESS_DENIED
    assert reasons["ats"]["code"] != source_access.NOT_DETERMINED


def test_a_202_that_carried_a_page_is_not_a_bot_check():
    pages = [page("https://acme.com", 202, size=40_000), page("https://acme.com/careers", 404)]
    found = source_access.access_status({diagnostics.KEY: {"version": 1, "pages": pages, "attempts": []}})
    assert found is None or found["status"] != source_access.ACCESS_DENIED


# --- PrismHR Hire ----------------------------------------------------------------------------------------------

def test_a_careers_page_linking_prismhr_hire_names_the_vendor():
    body = '<a href="https://acme-exchange-inc.prismhr-hire.com/">View open positions</a>'
    hints = diagnostics.vendor_hints(body, with_url=True)
    assert [(h["vendor"], h["host"]) for h in hints] == [("PrismHR Hire", "acme-exchange-inc.prismhr-hire.com")]
    assert diagnostics.vendor_hints('<a href="https://prismhr-hire.com.example.net/">x</a>') == []


# --- Gem's embed script ----------------------------------------------------------------------------------------

GEM_EMBED = ('<script>window.__gemJobBoardUrl = "https://jobs.gem.com/acme-inc-"</script>'
             '<script src="https://jobs.gem.com/gem/embed"></script>')


def test_gems_embed_script_is_not_a_link_to_gems_own_board():
    assert ats.board_links(GEM_EMBED) == [("gem", "acme-inc-")]
    # Gem's own board is still a board when a page links it.
    assert ("gem", "gem") in ats.board_links('<a href="https://jobs.gem.com/gem">Jobs at Gem</a>')
    assert ("gem", "gem") in ats.board_links('<a href="https://jobs.gem.com/gem/embedded-role">Role</a>')


def test_an_embedded_gem_board_is_detected_from_the_careers_page():
    post = {"id": "p1", "title": "Engineer", "absolute_url": "https://jobs.gem.com/acme-inc-/p1",
            "location": {"name": "Chicago"}}
    api = gem.BASE + "/{}/job_posts/"
    web = Web(pages={"https://acme.com/careers": (200, "<html><h1>Open positions</h1>" + GEM_EMBED + "</html>")},
              jsons={api.format("acme-inc-"): (200, [post]), api.format("gem"): (200, [dict(post, id="g1")])})
    found = run(ats.detect(web, "acme.com", "Acme"))
    assert found[:3] == ("gem", "acme-inc-", "careers_page")
