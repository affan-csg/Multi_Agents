"""The company's own site is read before the model is asked, and what it states
helps rejected claims earn acceptance. Offline: every fetch is a fake."""

from __future__ import annotations

import asyncio

from csg.discovery import research, site_profile
from csg.models import Company
from tests.test_site_profile import FakeFetcher, HOME_HTML, TEAM_HTML, _page, _site_pages


def _run(coro):
    return asyncio.run(coro)


# --- the challenge rule -----------------------------------------------------------------

def test_a_normal_page_that_embeds_a_captcha_is_not_a_challenge():
    body = ("<html><head><script src='https://www.google.com/recaptcha/api.js'></script></head><body>"
            + "<p>Acme builds software for operations teams and has done so for years.</p>" * 60 + "</body></html>")
    assert site_profile._challenged(_page("https://acme.com", body)) is False


def test_a_stub_that_asks_for_proof_of_humanity_is_a_challenge():
    assert site_profile._challenged(_page("https://acme.com", "<html><title>Just a moment...</title></html>"))
    assert site_profile._challenge_marker(_page("https://acme.com", "x", status=403)) == "http_403"


def test_a_walled_bare_domain_does_not_hide_the_www_site():
    pages = {
        "https://acme.com": _page("https://acme.com", "denied", status=403),
        **{url.replace("https://acme.com", "https://www.acme.com"): page for url, page in _site_pages().items()},
    }
    pages = {u: (site_profile.FetchedPage(url=u, status=p.status, body=p.body, content_type=p.content_type))
             for u, p in pages.items()}
    read = _run(site_profile.read_site(Company(domain="acme.com", name="Acme"), fetcher=FakeFetcher(pages)))
    assert read.home is not None and read.home.url == "https://www.acme.com"
    assert read.metadata["attempts"][0]["marker"] == "http_403"
    assert len(read.pages) > 1


def test_a_site_that_now_belongs_to_another_organisation_is_recorded_not_called_down():
    class Redirecting(FakeFetcher):
        async def fetch(self, url, **kw):
            self.requests.append(url)
            if url.endswith("/robots.txt"):
                return site_profile.FetchedPage(url=url, status=404)
            return site_profile.FetchedPage(url=url, error="host_outside_domain: www.sophos.com")

    company = Company(domain="secureworks.com", name="Secureworks",
                      research_outcomes={"_identity": {"proof": "home page does not redirect to another brand"}})
    read = _run(site_profile.read_site(company, fetcher=Redirecting({})))
    assert read.metadata["status"] == "redirected_off_domain"
    assert read.metadata["redirects_to"] == "sophos.com"
    assert company.research_outcomes["_identity"]["redirects_to"] == "sophos.com"
    assert company.research_outcomes["_identity"]["signal"] == "site_redirects_to_another_organisation"


def test_pages_behind_a_walled_home_page_are_still_read():
    walled = {"https://acme.com": _page("https://acme.com", "x", status=403),
              "https://www.acme.com": _page("https://www.acme.com", "x", status=403),
              "http://acme.com": _page("http://acme.com", "x", status=403),
              "https://acme.com/about": _page(
                  "https://acme.com/about",
                  "<html><body><h1>About Acme</h1><p>Acme is headquartered in Austin, TX.</p></body></html>")}
    read = _run(site_profile.read_site(Company(domain="acme.com", name="Acme"), fetcher=FakeFetcher(walled)))
    assert read.metadata["status"] == "challenged"
    assert read.home is None and [p.url for p in read.pages] == ["https://acme.com/about"]


# --- one crawl, read once -----------------------------------------------------------------

def test_profiling_reuses_a_crawl_that_was_already_read(enable_official_site_profile):
    company = Company(domain="acme.com", name="Acme")
    fetcher = FakeFetcher(_site_pages())
    read = _run(site_profile.read_site(company, fetcher=fetcher))
    fetched = len(fetcher.requests)
    profile = _run(site_profile.profile_official_site(company, fetcher=fetcher, site=read))
    assert profile["status"] == "ok" and len(fetcher.requests) == fetched      # nothing fetched twice
    assert company.description


def test_a_stashed_crawl_is_taken_once():
    company = Company(domain="acme.com", name="Acme")
    read = _run(site_profile.read_site(company, fetcher=FakeFetcher(_site_pages())))
    site_profile.stash_read("acme.com", read)
    assert site_profile.take_read("acme.com") is read
    assert site_profile.take_read("acme.com") is None


def test_the_site_is_summarised_for_the_model_as_aiming_context_only():
    company = Company(domain="acme.com", name="Acme")
    read = _run(site_profile.read_site(company, fetcher=FakeFetcher(_site_pages())))
    text = site_profile.prompt_context(company, read)
    assert "not yet a verified claim" in text and "do not cite" in text
    assert "Alex Kim" in text and "Austin" in text


def test_reading_the_site_first_keeps_pages_for_confirmation_and_context(monkeypatch):
    company = Company(domain="acme.com", name="Acme")
    read = _run(site_profile.read_site(company, fetcher=FakeFetcher(_site_pages())))

    async def fake_read_site(c, **_kw):
        return read

    monkeypatch.setattr(site_profile, "read_site", fake_read_site)
    async def go():
        research._site_context.set("")
        documents = await research._read_own_site(company)
        return documents, research._site_context.get()      # the context the stages will be asked in

    documents, context = _run(go())
    assert documents and all(hasattr(d, "blocks") for d in documents)
    assert "Alex Kim" in context
    assert site_profile.take_read("acme.com") is read


# --- more page kinds --------------------------------------------------------------------------

def test_legal_partner_news_and_investor_pages_are_recognised():
    kinds = {url: site_profile._page_kind(url) for url in (
        "https://acme.com/legal/terms-of-use", "https://acme.com/partners", "https://acme.com/newsroom",
        "https://acme.com/investor-relations", "https://acme.com/about")}
    assert kinds["https://acme.com/legal/terms-of-use"] == "legal"
    assert kinds["https://acme.com/partners"] == "partners"
    assert kinds["https://acme.com/newsroom"] == "news"
    assert kinds["https://acme.com/investor-relations"] == "investors"
    assert kinds["https://acme.com/about"] == "about"


# --- a site fact fills a field the model could not source ------------------------------------------

def _apply(company, code):
    company.research_outcomes["official_website"] = {
        "status": "found_but_rejected", "criterion": "automatic_official_website",
        "reason": "x", "reason_code": code, "candidate": {"value": "https://acme.com"}}
    fact = site_profile.SiteFact("official_website", "https://acme.com/", "https://acme.com/", "Acme Security")
    return site_profile._apply_facts(company, [fact], retrieved_at="2026-12-06T12:00:00+00:00")


def test_a_site_fact_fills_a_field_whose_claim_was_only_left_ungrounded():
    company = Company(domain="acme.com", name="Acme")
    assert _apply(company, "grounding_unavailable") == {"official_website"}
    outcome = company.research_outcomes["official_website"]
    assert outcome["status"] == "accepted_and_mapped" and outcome["verification"] == "official_site_fetch"
    assert "candidate" not in outcome and "reason_code" not in outcome


def test_a_site_fact_never_overturns_a_claim_refused_on_its_merits():
    company = Company(domain="acme.com", name="Acme")
    assert _apply(company, "website_host_mismatch") == set()
    outcome = company.research_outcomes["official_website"]
    assert outcome["status"] == "found_but_rejected" and outcome["site_candidate"]["source_url"]


# --- market stage and scoped prompts -----------------------------------------------------------------

def test_the_market_stage_asks_for_products_customers_partners_news_initiatives_and_challenges():
    assert research._STAGE_ORDER[-1] == "market"
    assert set(research._STAGE_FIELDS["market"]) == {
        "products", "customers", "partnerships", "recent_news", "initiatives", "stated_challenges"}
    prompt = research._render_prompt("acme.com", "Acme", research._STAGE_FIELDS["market"], "")
    for key in ("customers_source_url", "partnerships", "recent_news", "stated_challenges"):
        assert f'"{key}' in prompt
    assert '"official_website"' not in prompt and '"headquarters"' not in prompt     # only its own keys
    assert "never infer a pain point" in prompt.lower()


def test_each_stage_prompt_lists_only_its_own_core_keys_and_caps_excerpts():
    identity = research._render_prompt("acme.com", "Acme", research._STAGE_FIELDS["identity"], "")
    assert '"headquarters"' in identity and '"leadership"' not in identity and '"revenue"' not in identity
    profile = research._render_prompt("acme.com", "Acme", research._STAGE_FIELDS["profile"], "")
    assert '"leadership"' in profile and '"official_website"' not in profile
    assert "at most 25 words" in identity
    full = research._render_prompt("acme.com", "Acme", None, "")
    assert all(f'"{key}"' in full for key in ("official_website", "revenue", "leadership", "classification_evidence"))


def test_named_customers_are_organisations_not_headings():
    company = Company(domain="acme.com", name="Acme")
    url = "https://acme.com/customers/globex"
    data = {"customers": ["Globex Corporation", "Initech", "Learn more"],
            "customers_source_url": url, "customers_excerpt": "Globex Corporation and Initech use Acme."}
    research._apply_firmographics(
        company, data, source="gemini_grounded_search", allowed_source_urls={url},
        grounding_supports={url: ["Globex Corporation and Initech use Acme to run operations."]},
        grounding_available=True, searched_fields={"customers"}, stage="market")
    outcome = company.research_outcomes["customers"]
    assert outcome["status"] == "accepted_and_mapped"
    assert outcome["value"] == ["Globex Corporation", "Initech"]
