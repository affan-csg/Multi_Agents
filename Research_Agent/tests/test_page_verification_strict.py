"""A page must state a descriptive claim as that field, about the company, and recently enough.

The four cases are the weak page-verified claims found in the live audit of the Final Test
companies (2026-12-06). Each stays a candidate; the controls beside it show the same kind of claim
still verifies when the page really states it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from csg import claim_matching as cm
from csg import page_confirmation, recovery
from csg.models import Company

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
UNGROUNDED = "provider grounding support was unavailable, so the claim could not be verified"


def _doc(url: str, *paragraphs: str, title: str, published: str | None = None) -> cm.Document:
    ld = ('<script type="application/ld+json">{"@type": "NewsArticle", "datePublished": "%s"}</script>'
          % published) if published else ""
    html = (f"<html><head><title>{title}</title>{ld}</head><body><h1>{title}</h1>"
            + "".join(f"<p>{p}</p>" for p in paragraphs) + "</body></html>")
    return cm.read_document(url, html)


class FakeReader:
    def __init__(self, pages: dict[str, cm.Document] | None = None) -> None:
        self.pages = pages or {}

    def read(self, url: str) -> asyncio.Task:
        async def _one() -> page_confirmation.PageRead:
            doc = self.pages.get(url)
            if doc is None:
                return page_confirmation.PageRead(url, 404, failure="http_404")
            return page_confirmation.PageRead(url, 200, document=doc)
        return asyncio.ensure_future(_one())


def _candidate(company: Company, field: str, value, url: str, stage: str = "profile") -> None:
    company.research_outcomes[field] = {
        "status": "found_but_rejected", "criterion": f"c_{field}", "checked_at": "now",
        "reason": UNGROUNDED, "reason_code": "grounding_unavailable"}
    recovery.capture_candidates(company, {field: value, f"{field}_source_url": url}, [field], {}, stage=stage)


def _recover(company: Company, *, own: list[cm.Document] | None = None,
             cited: dict[str, cm.Document] | None = None) -> dict:
    return asyncio.run(recovery.recover_candidates(
        company, reader=FakeReader(cited), documents=own or [], now=NOW))


def _stays_candidate(company: Company, field: str) -> dict:
    outcome = company.research_outcomes[field]
    assert outcome["status"] == "found_but_rejected"
    assert outcome.get("verification") != recovery.PAGE_VERIFIED
    assert outcome["candidate"]["value"], "the value is still kept, labelled and unverified"
    assert not [e for e in company.research_evidence if e.get("field") == field]
    return outcome["candidate"]["verification"]


def _verified(company: Company, field: str) -> None:
    outcome = company.research_outcomes[field]
    assert outcome["status"] == "accepted_and_mapped"
    assert outcome["verification"] == recovery.PAGE_VERIFIED


# --- Pindrop business_model: a footnote is not a statement of the business model ---------

PINDROP_NEWS = "https://www.pindrop.com/company-news/pindrop-launches-pindrop-botstopper"


def test_a_warranty_footnote_does_not_verify_a_business_model():
    company = Company(domain="pindrop.com", name="Pindrop")
    _candidate(company, "business_model", "Subscription", PINDROP_NEWS)
    page = _doc(PINDROP_NEWS,
                "*Available with a 3-year subscription to the full Pindrop product suite. "
                "Terms and conditions apply: pindrop.com/statement-of-the-pindrop-pulse-warranty/",
                title="Pindrop launches BotStopper", published="2026-09-16")
    report = _recover(company, own=[page])
    assert report["verified"] == 0
    verdict = _stays_candidate(company, "business_model")
    assert verdict["result"] == cm.INCONCLUSIVE and "footnote" in verdict["reason"]


def test_the_word_alone_without_a_statement_of_the_model_does_not_verify_it():
    company = Company(domain="pindrop.com", name="Pindrop")
    _candidate(company, "business_model", "Subscription", PINDROP_NEWS)
    page = _doc(PINDROP_NEWS, "Pindrop offers a free trial of its subscription for qualified teams.",
                title="Pindrop pricing")
    assert _recover(company, own=[page])["verified"] == 0
    assert "does not state it as the company's business_model" in _stays_candidate(
        company, "business_model")["reason"]


def test_a_page_that_states_the_business_model_still_verifies_it():
    company = Company(domain="pindrop.com", name="Pindrop")
    claim = "Pindrop is offered as enterprise SaaS and embedded meeting integrations"
    _candidate(company, "business_model", claim, "https://www.pindrop.com/platform")
    page = _doc("https://www.pindrop.com/platform", claim + ".", title="Pindrop platform")
    assert _recover(company, own=[page])["verified"] == 1
    _verified(company, "business_model")


# --- Pindrop target_industries: one word of three is not what the claim says ---------------

PINDROP_THREE = ["Financial institutions", "Insurers", "Healthcare organizations"]


def test_one_industry_out_of_three_does_not_verify_the_list():
    company = Company(domain="pindrop.com", name="Pindrop")
    _candidate(company, "target_industries", PINDROP_THREE, PINDROP_NEWS)
    page = _doc(PINDROP_NEWS,
                "Pindrop is trusted by 14 of the top 20 banks, five of the top seven insurers and three "
                "of the largest healthcare providers.", title="Pindrop launches BotStopper",
                published="2026-09-16")
    assert _recover(company, own=[page])["verified"] == 0
    verdict = _stays_candidate(company, "target_industries")
    assert verdict["result"] == cm.INCONCLUSIVE and "1 of 3" in verdict["reason"]
    assert company.research_outcomes["target_industries"]["candidate"]["value"] == PINDROP_THREE


def test_a_page_that_states_the_industries_verifies_them():
    company = Company(domain="pindrop.com", name="Pindrop")
    _candidate(company, "target_industries", PINDROP_THREE, "https://www.pindrop.com/company")
    page = _doc("https://www.pindrop.com/company",
                "Pindrop protects billions of high-risk interactions for enterprises, including leading "
                "financial institutions, insurers, and healthcare organizations.", title="Pindrop company")
    assert _recover(company, own=[page])["verified"] == 1
    _verified(company, "target_industries")
    assert company.research_outcomes["target_industries"]["page_verified"]["values_confirmed"] == 3


def test_a_generic_category_needs_the_company_in_its_sentence():
    company = Company(domain="acme.com", name="Acme")
    _candidate(company, "target_industries", ["Insurers"], "https://www.acme.com/solutions")
    page = _doc("https://www.acme.com/solutions", "Many insurers struggle with fraud. Acme builds software.",
                title="Acme solutions")
    assert _recover(company, own=[page])["verified"] == 0
    assert "does not tie the category to this company" in _stays_candidate(
        company, "target_industries")["reason"]


# --- Secureworks products: an old, undated filing cannot describe the company today -----------

SEC = "https://www.sec.gov/Archives/edgar/data/1468666/000146866624000016/scwx-20240202.htm"
SEC_TEXT = ("Taegis ManagedXDR provides customers with access to the same intuitive interface and platform "
            "as our Secureworks analysts to collaborate in the ways customers prefer. Customers can reach "
            "our analysts directly 24/7 via live chat functionality in Taegis XDR.")


def test_an_undated_filing_does_not_verify_the_products_sold_today():
    company = Company(domain="secureworks.com", name="Secureworks")
    _candidate(company, "products", ["Taegis XDR", "Taegis ManagedXDR"], SEC, stage="market")
    cited = {SEC: _doc(SEC, SEC_TEXT, title="Secureworks Corp - Form 10-K")}
    assert _recover(company, cited=cited)["verified"] == 0
    assert _stays_candidate(company, "products")["result"] == cm.STATED_UNDATED


def test_a_dated_old_filing_does_not_verify_the_products_sold_today():
    company = Company(domain="secureworks.com", name="Secureworks")
    _candidate(company, "products", ["Taegis XDR", "Taegis ManagedXDR"], SEC, stage="market")
    cited = {SEC: _doc(SEC, SEC_TEXT, title="Secureworks Corp - Form 10-K", published="2024-02-02")}
    assert _recover(company, cited=cited)["verified"] == 0
    verdict = _stays_candidate(company, "products")
    assert verdict["result"] == cm.STATED_HISTORICAL and "2024-02-02" in verdict["reason"]


def test_the_companys_current_page_still_verifies_its_products():
    company = Company(domain="secureworks.com", name="Secureworks")
    _candidate(company, "products", ["Taegis XDR", "Taegis ManagedXDR"], "https://www.secureworks.com/products",
               stage="market")
    page = _doc("https://www.secureworks.com/products", SEC_TEXT, title="Secureworks products")
    assert _recover(company, own=[page])["verified"] == 1
    _verified(company, "products")


# --- BeyondTrust description: a corrupted, dated tagline ------------------------------------

BT = "https://beekeepers.beyondtrust.com/company-news-69/who-is-beyondtrust-6964"
TAGLINE = "BeyondTrust is the global identity security leader protecting Paths to Privilege"


def test_a_description_with_a_corrupted_character_is_not_verified():
    company = Company(domain="beyondtrust.com", name="BeyondTrust")
    _candidate(company, "description", TAGLINE + "�.", BT)
    page = _doc(BT, TAGLINE + "�. Our identity-centric approach goes beyond securing privileges.",
                title="Who is BeyondTrust", published="2026-10-01")
    assert _recover(company, own=[page])["verified"] == 0
    assert "corrupted" in _stays_candidate(company, "description")["reason"]


def test_a_description_from_a_year_old_news_post_is_not_verified():
    company = Company(domain="beyondtrust.com", name="BeyondTrust")
    _candidate(company, "description", TAGLINE + ".", BT)
    page = _doc(BT, TAGLINE + ". Our identity-centric approach goes beyond securing privileges.",
                title="Who is BeyondTrust", published="2025-06-12")
    assert _recover(company, own=[page])["verified"] == 0
    assert _stays_candidate(company, "description")["result"] == cm.STATED_HISTORICAL


def test_a_clean_description_on_the_standing_page_still_verifies():
    company = Company(domain="beyondtrust.com", name="BeyondTrust")
    _candidate(company, "description", TAGLINE + ".", "https://www.beyondtrust.com/")
    page = _doc("https://www.beyondtrust.com/", TAGLINE + ". Our identity-centric approach goes beyond "
                "securing privileges.", title="BeyondTrust")
    assert _recover(company, own=[page])["verified"] == 1
    _verified(company, "description")


# --- the stricter rules leave historical facts and dedicated matchers alone ------------------

def test_a_historical_fact_is_not_aged_out():
    company = Company(domain="pindrop.com", name="Pindrop")
    _candidate(company, "subsidiaries", ["Next Caller"], "https://www.pindrop.com/about", stage="identity")
    page = _doc("https://www.pindrop.com/about", "Next Caller is a subsidiary of Pindrop.",
                title="About Pindrop", published="2018-01-01")
    assert _recover(company, own=[page])["verified"] == 1
    _verified(company, "subsidiaries")
