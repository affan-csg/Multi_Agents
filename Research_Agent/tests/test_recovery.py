"""Rejected values are kept as candidates and confirmed on the pages they cite.

The rules under test: a candidate is never a fact; only a page that states the
claim, from a source of enough authority, turns one into an accepted field; and
a rejection that was a judgement about the claim cannot be overturned by a page.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from csg import claim_matching as cm
from csg import page_confirmation, recovery
from csg.discovery import research
from csg.models import Company

REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAAA"
UNGROUNDED = "provider grounding support was unavailable, so the claim could not be verified"


def _page(url: str, *paragraphs: str, title: str = "Acme Corp") -> page_confirmation.PageRead:
    html = f"<html><head><title>{title}</title></head><body><h1>{title}</h1>" + "".join(
        f"<p>{p}</p>" for p in paragraphs) + "</body></html>"
    return page_confirmation.PageRead(url, 200, document=cm.read_document(url, html))


def _failed(url: str, failure: str = "http_403") -> page_confirmation.PageRead:
    return page_confirmation.PageRead(url, 403, failure=failure)


class FakeReader:
    """Serves prepared pages the way PageReader does: one task per URL."""

    def __init__(self, pages: dict[str, page_confirmation.PageRead]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    def read(self, url: str) -> asyncio.Task:
        self.requested.append(url)

        async def _one() -> page_confirmation.PageRead:
            return self.pages.get(url) or _failed(url, "http_404")

        return asyncio.ensure_future(_one())


def _rejected(company: Company, field: str, code: str = "grounding_unavailable",
              reason: str = UNGROUNDED) -> None:
    company.research_outcomes[field] = {
        "status": "found_but_rejected", "criterion": f"c_{field}", "checked_at": "now",
        "reason": reason, "reason_code": code,
    }


def _run(coro):
    return asyncio.run(coro)


# --- capture ---------------------------------------------------------------------

def test_a_rejected_value_is_kept_as_a_candidate_and_never_as_a_fact():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "headquarters")
    data = {"headquarters": {"city": "Austin", "state": "TX"},
            "headquarters_source_url": REDIRECT, "headquarters_excerpt": "Acme is in Austin, TX."}
    redirects = {research._normalize_grounding_url(REDIRECT): "https://www.acme.com/contact"}

    assert recovery.capture_candidates(company, data, ["headquarters"], redirects, stage="identity") == 1

    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "found_but_rejected"
    candidate = outcome["candidate"]
    assert candidate["value"] == {"city": "Austin", "state": "TX"}
    assert candidate["source_url"] == "https://www.acme.com/contact"     # the real page, not Google's redirect
    assert candidate["reason_code"] == "grounding_unavailable"
    assert candidate["verification"] is None
    # Not a fact: the typed field the score reads stays empty.
    assert company.headquarters is None
    assert company.research_evidence == []


def test_an_accepted_field_has_no_candidate():
    company = Company(domain="acme.com", name="Acme")
    company.research_outcomes["industry"] = {"status": "accepted_and_mapped"}
    data = {"industry": "Software", "industry_source_url": "https://acme.com"}
    assert recovery.capture_candidates(company, data, ["industry"], {}, stage="financials") == 0
    assert "candidate" not in company.research_outcomes["industry"]


def test_a_depth_value_that_is_not_usable_is_kept_but_never_verified():
    company = Company(domain="acme.com", name="Acme")
    company.research_outcomes["founded_year"] = {
        "status": "found_but_rejected", "reason": "not a plausible year", "reason_code": "rejected"}
    recovery.capture_candidates(company, {"founded_year": "long ago", "founded_year_source_url": "https://acme.com/about"},
                                ["founded_year"], {}, stage="identity")
    candidate = company.research_outcomes["founded_year"]["candidate"]
    assert candidate["shape_valid"] is False
    pages = FakeReader({"https://acme.com/about": _page("https://acme.com/about", "Acme was founded long ago.")})
    report = _run(recovery.recover_candidates(company, reader=pages))
    assert report["attempted"] == 0 and "long ago" not in str(company.research_evidence)


# --- verification on the cited page -------------------------------------------------

def test_a_page_that_states_the_claim_makes_it_page_verified_not_grounded():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "headquarters")
    recovery.capture_candidates(
        company, {"headquarters": {"city": "Austin", "state": "TX", "country": "United States"},
                  "headquarters_source_url": "https://www.acme.com/contact"},
        ["headquarters"], {}, stage="identity")
    page = _page("https://www.acme.com/contact",
                 "Acme Corp is headquartered at 100 Congress Avenue, Austin, TX 78701.")

    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://www.acme.com/contact": page})))

    assert report["verified"] == 1 and report["fields"] == ["headquarters"]
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "accepted_and_mapped"
    assert outcome["verification"] == "page_verified"
    assert outcome["page_verified"]["url"] == "https://www.acme.com/contact"
    assert "candidate" not in outcome and "_candidates" not in company.research_outcomes
    # The country the page does not state is not carried with the claim.
    assert company.headquarters.value == {"city": "Austin", "state": "TX"}
    item = next(e for e in company.research_evidence if e["field"] == "headquarters")
    assert item["verification_path"] == "page_verified"
    assert item["page_check"]["result"] == "confirmed"          # the page was read for it


def test_a_page_that_does_not_state_the_claim_leaves_it_a_candidate():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "headquarters")
    recovery.capture_candidates(
        company, {"headquarters": {"city": "Boston", "state": "MA"},
                  "headquarters_source_url": "https://www.acme.com/contact"}, ["headquarters"], {}, stage="identity")
    page = _page("https://www.acme.com/contact", "Acme Corp is headquartered at 100 Congress Avenue, Austin, TX.")

    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://www.acme.com/contact": page})))

    assert report["verified"] == 0
    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "found_but_rejected"
    assert outcome["candidate"]["verification"]["result"] in (cm.NOT_STATED, cm.CONTRADICTED, cm.INCONCLUSIVE)
    assert company.headquarters is None


def test_a_page_that_cannot_be_read_is_recorded_not_accepted():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "legal_name")
    recovery.capture_candidates(
        company, {"legal_name": "Acme Corporation", "legal_name_source_url": "https://pitchbook.com/acme"},
        ["legal_name"], {}, stage="identity")
    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://pitchbook.com/acme": _failed("https://pitchbook.com/acme")})))
    assert report["verified"] == 0
    verification = company.research_outcomes["legal_name"]["candidate"]["verification"]
    assert verification["result"] == cm.UNAVAILABLE and "403" in verification["reason"]


def test_a_publisher_of_low_authority_cannot_settle_a_claim():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "headquarters")
    recovery.capture_candidates(
        company, {"headquarters": {"city": "Austin", "state": "TX"},
                  "headquarters_source_url": "https://random-directory.example/acme"}, ["headquarters"], {}, stage="identity")
    page = _page("https://random-directory.example/acme", "Acme Corp is headquartered in Austin, TX.",
                 title="Acme Corp profile")
    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://random-directory.example/acme": page})))
    assert report["verified"] == 0
    assert company.research_outcomes["headquarters"]["candidate"]["verification"]["result"] == cm.LOW_AUTHORITY


def test_a_rejection_that_was_a_judgement_cannot_be_overturned_by_a_page():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "funding", code="financial_concept_mismatch",
              reason="financial metric mismatch: a valuation, not funding")
    recovery.capture_candidates(
        company, {"funding": "$100M valuation", "funding_source_url": "https://www.acme.com/news"},
        ["funding"], {}, stage="financials")
    reader = FakeReader({"https://www.acme.com/news": _page("https://www.acme.com/news", "Acme Corp has a $100M valuation.")})
    report = _run(recovery.recover_candidates(company, reader=reader))
    assert report["attempted"] == 0 and reader.requested == []
    assert company.research_outcomes["funding"]["status"] == "found_but_rejected"


# --- verification on the company's own pages -------------------------------------------

def test_the_companys_own_page_confirms_a_claim_whose_cited_page_was_blocked():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "legal_name")
    recovery.capture_candidates(
        company, {"legal_name": "Acme Corporation, Inc.", "legal_name_source_url": "https://pitchbook.com/acme"},
        ["legal_name"], {}, stage="identity")
    own = cm.read_document(
        "https://www.acme.com/legal/terms",
        "<html><head><title>Terms of use - Acme Corp</title></head><body>"
        "<p>These terms are between you and Acme Corporation, Inc., a Delaware corporation (Acme).</p></body></html>")
    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://pitchbook.com/acme": _failed("https://pitchbook.com/acme")}),
        documents=[own]))
    assert report["verified"] == 1 and report["own_site"] == 1
    outcome = company.research_outcomes["legal_name"]
    assert outcome["status"] == "accepted_and_mapped"
    assert outcome["page_verified"]["own_site"] is True
    assert outcome["page_verified"]["url"] == "https://www.acme.com/legal/terms"


def test_each_leader_is_confirmed_on_its_own_page():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "leadership")
    recovery.capture_candidates(company, {"leadership": [
        {"name": "Jane Doe", "title": "Chief Executive Officer", "source_url": "https://www.acme.com/team",
         "excerpt": "Jane Doe, Chief Executive Officer"},
        {"name": "Sam Roe", "title": "Chief Technology Officer", "source_url": "https://www.acme.com/team",
         "excerpt": "Sam Roe, CTO"},
    ]}, ["leadership"], {}, stage="profile")
    page = _page("https://www.acme.com/team", "Jane Doe is the Chief Executive Officer of Acme Corp.",
                 "Our leadership team includes several executives across the company.")
    report = _run(recovery.recover_candidates(
        company, reader=FakeReader({"https://www.acme.com/team": page})))
    assert report["verified"] == 1
    claims = [e["claim"] for e in company.research_evidence if e["field"] == "leadership"]
    assert {"name": "Jane Doe", "title": "Chief Executive Officer"} in claims
    assert all(c["name"] != "Sam Roe" for c in claims)          # the page does not state the second person


def test_a_candidate_is_dropped_once_the_field_is_accepted_some_other_way():
    company = Company(domain="acme.com", name="Acme")
    _rejected(company, "industry")
    recovery.capture_candidates(company, {"industry": "Software", "industry_source_url": "https://acme.com"},
                                ["industry"], {}, stage="financials")
    assert "candidate" in company.research_outcomes["industry"]
    company.research_outcomes["industry"] = {"status": "accepted_and_mapped"}
    recovery.attach(company)
    assert "_candidates" not in company.research_outcomes


def test_a_candidate_is_checked_once_even_if_verification_is_called_again():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "legal_name")
    recovery.capture_candidates(
        company, {"legal_name": "Acme Corporation", "legal_name_source_url": "https://pitchbook.com/acme"},
        ["legal_name"], {}, stage="identity")
    reader = FakeReader({"https://pitchbook.com/acme": _failed("https://pitchbook.com/acme")})
    _run(recovery.recover_candidates(company, reader=reader))
    _run(recovery.recover_candidates(company, reader=reader))
    assert reader.requested.count("https://pitchbook.com/acme") == 1


def test_candidates_never_reach_scoring_inputs():
    """A company with only candidates scores as one with no verified facts."""
    company = Company(domain="acme.com", name="Acme")
    for field in ("headquarters", "employee_range", "revenue", "funding"):
        _rejected(company, field)
    recovery.capture_candidates(company, {
        "headquarters": {"city": "Austin", "state": "TX"}, "headquarters_source_url": "https://acme.com/c",
        "employee_range": "500-1000", "employee_range_source_url": "https://acme.com/a",
        "revenue": "$50M", "revenue_source_url": "https://acme.com/r",
        "funding": "$10M Series A", "funding_source_url": "https://acme.com/f",
    }, ["headquarters", "employee_range", "revenue", "funding"], {}, stage="financials")
    assert (company.headquarters, company.employee_count, company.revenue, company.funding) == (None, None, None, None)
    assert company.research_evidence == []
    assert all(company.research_outcomes[f]["status"] == "found_but_rejected"
               for f in ("headquarters", "employee_range", "revenue", "funding"))


# --- the whole flow ------------------------------------------------------------------

def test_an_ungrounded_reply_is_confirmed_on_its_cited_page_without_a_blind_retry(monkeypatch):
    # The page-confirmation path: used when model_reported acceptance is switched off
    # (RESEARCH_MODEL_REPORTED=false); by default the value is accepted on the first answer.
    monkeypatch.setattr(recovery, "MODEL_REPORTED_ENABLED", False)
    """The staged flow end to end: no grounding metadata comes back, the values are kept,
    the page they cite states one of them, and no stage is bought a second time."""
    import json
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    sys.path.insert(0, str(Path(__file__).parent))
    import test_research_phase2 as t2
    from csg.discovery import site_profile

    sent: list[str] = []

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs["contents"]
                sent.append(prompt)
                text = json.dumps(t2._payload_for(prompt))
                # Searches ran and no source came back: the observed failure.
                return SimpleNamespace(text=text, candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(
                    grounding_chunks=[], grounding_supports=[], web_search_queries=["acme"]))])

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient())
    monkeypatch.setattr(research, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(research, "PAGE_RECOVERY", True)

    page_html = ("<html><head><title>About Acme</title></head><body><h1>About Acme</h1>"
                 "<p>Acme is headquartered in Austin, TX, United States, and builds workflow software.</p></body></html>")

    class PageServer:
        async def fetch(self, url, **_options):
            if url.endswith("/robots.txt"):
                return site_profile.FetchedPage(url=url, status=404)
            if url.rstrip("/") == t2.ABOUT_URL.rstrip("/"):
                return site_profile.FetchedPage(url=url, status=200, body=page_html, content_type="text/html")
            return site_profile.FetchedPage(url=url, error="not served in this test")

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr(page_confirmation, "new_fetcher", PageServer)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)

    company = Company(domain="acme.com", name="Acme")
    _run(research.enrich_company_firmographics(company))

    outcome = company.research_outcomes["headquarters"]
    assert outcome["status"] == "accepted_and_mapped" and outcome["verification"] == "page_verified"
    assert company.headquarters is not None and company.headquarters.value["city"] == "Austin"
    # Values the page does not state stay candidates; they are not facts.
    revenue = company.research_outcomes["revenue"]
    assert revenue["status"] == "found_but_rejected" and revenue["candidate"]["value"] == "$50M"
    assert company.revenue is None
    # Every stage was asked once; the one extra question is the targeted gap call, not a retry.
    stage_prompts = [p for p in sent if "TARGETED GAP INVESTIGATION" not in p]
    assert len(stage_prompts) == len(research._STAGE_ORDER)


def test_a_short_category_needs_a_sentence_that_names_the_company():
    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "business_category")
    recovery.capture_candidates(
        company, {"business_category": "Software", "business_category_source_url": "https://www.acme.com/solutions"},
        ["business_category"], {}, stage="identity")
    heading_only = cm.read_document(
        "https://www.acme.com/solutions",
        "<html><head><title>Solutions - Acme Corp</title></head><body><h2>What is AI governance software?</h2>"
        "<p>Governance keeps AI systems accountable across the organisation.</p></body></html>")
    report = _run(recovery.recover_candidates(company, reader=FakeReader({}), documents=[heading_only]))
    assert report["verified"] == 0                      # the words are on the page, about no one

    company = Company(domain="acme.com", name="Acme Corp")
    _rejected(company, "business_category")
    recovery.capture_candidates(
        company, {"business_category": "Cybersecurity", "business_category_source_url": "https://www.acme.com/about"},
        ["business_category"], {}, stage="identity")
    about = cm.read_document(
        "https://www.acme.com/about",
        "<html><head><title>About Acme Corp</title></head><body>"
        "<p>Acme Corp is a cybersecurity company that protects contact centres from fraud.</p></body></html>")
    report = _run(recovery.recover_candidates(company, reader=FakeReader({}), documents=[about]))
    assert report["verified"] == 1
    assert company.research_outcomes["business_category"]["verification"] == "page_verified"
