"""Phase 3: deep official-website research.

Fake fetchers only -- sitemap discovery, page-type prioritisation, structured
extraction and bounded crawling, with no network access.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from csg.discovery import site_profile
from csg.models import Company

# The suite stubs the profiler unless a test opts in; every test here injects
# its own fake fetcher, so no request can leave the process.
pytestmark = pytest.mark.usefixtures("enable_official_site_profile")


def _page(url: str, body: str, status: int = 200) -> site_profile.FetchedPage:
    return site_profile.FetchedPage(
        url=url, status=status, body=body, content_type="text/html",
    )


class FakeFetcher:
    def __init__(self, pages: dict[str, site_profile.FetchedPage]):
        self.pages = pages
        self.requests: list[str] = []

    async def fetch(
        self, url: str, *, max_bytes: int = site_profile.MAX_BYTES,
        domain: str = "",
    ) -> site_profile.FetchedPage:
        self.requests.append(url)
        return self.pages.get(url) or site_profile.FetchedPage(url=url, status=404)


def _profile(company: Company, pages: dict[str, site_profile.FetchedPage], fetcher=None):
    fetcher = fetcher or FakeFetcher(pages)
    metadata = asyncio.run(site_profile.profile_official_site(
        company, fetcher=fetcher, now=datetime(2026, 11, 1, tzinfo=timezone.utc),
    ))
    return metadata, fetcher


def _org_json_ld() -> str:
    return json.dumps({
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "Acme",
        "legalName": "Acme Security Technologies, Inc.",
        "foundingDate": "2014-03-01",
        "parentOrganization": {"@type": "Organization", "name": "Acme Holdings"},
        "address": [
            {"@type": "PostalAddress", "addressLocality": "Austin",
             "addressRegion": "TX", "addressCountry": "US"},
            {"@type": "PostalAddress", "addressLocality": "Denver",
             "addressRegion": "CO", "addressCountry": "US"},
        ],
    })


def _single_page_site(json_ld: str) -> dict[str, site_profile.FetchedPage]:
    html = (
        "<html><head><title>Acme Security</title>"
        '<meta name="description" content="Acme provides identity security and '
        'compliance automation for mid-market companies.">'
        '<link rel="canonical" href="https://acme.com/">'
        f'<script type="application/ld+json">{json_ld}</script>'
        '<script src="/wp-content/theme/app.js"></script>'
        "</head><body>"
        '<a href="https://www.linkedin.com/company/acme-security/">LinkedIn</a>'
        "<h2>Trusted by</h2><ul><li>Northwind</li><li>Contoso</li></ul>"
        '<a href="/customers/northwind"><img alt="Northwind logo" src="n.svg"></a>'
        '<a href="/customers/contoso"><img alt="Contoso logo" src="c.svg"></a>'
        "</body></html>"
    )
    return {
        "https://acme.com": _page("https://acme.com", html),
        "https://acme.com/robots.txt": _page(
            "https://acme.com/robots.txt", "User-agent: *\nAllow: /\n"
            "Sitemap: https://acme.com/sitemap.xml\n",
        ),
    }


# --- sitemap discovery and page prioritisation -----------------------------

def test_sitemap_and_nav_links_are_crawled_in_page_type_order():
    home = (
        "<html><head><title>Acme</title>"
        '<meta name="description" content="Acme provides identity security and '
        'compliance automation for mid-market companies.">'
        '<link rel="canonical" href="https://acme.com/"></head><body>'
        '<a href="/about">About</a>'
        "</body></html>"
    )
    sitemap = (
        '<?xml version="1.0"?><urlset>'
        "<url><loc>https://acme.com/customers</loc></url>"
        "<url><loc>https://acme.com/team</loc></url>"
        "<url><loc>https://acme.com/pricing</loc></url>"
        "</urlset>"
    )
    pages = {
        "https://acme.com": _page("https://acme.com", home),
        "https://acme.com/robots.txt": _page("https://acme.com/robots.txt", "User-agent: *\nAllow: /\n"),
        "https://acme.com/sitemap.xml": _page("https://acme.com/sitemap.xml", sitemap),
        "https://acme.com/about": _page("https://acme.com/about", "<h1>About Acme</h1>"),
        "https://acme.com/team": _page("https://acme.com/team", "<h1>Leadership</h1>"),
        "https://acme.com/customers": _page("https://acme.com/customers", "<h1>Customers</h1>"),
        "https://acme.com/pricing": _page("https://acme.com/pricing", "<h1>Pricing</h1>"),
    }
    company = Company(domain="acme.com", name="Acme")

    metadata, fetcher = _profile(company, pages)

    assert metadata["status"] == "ok"
    assert metadata["sitemap_url_count"] == 3
    kinds = [row["kind"] for row in metadata["pages"] if row.get("kind")]
    # Leadership is the highest-value page type, so it is fetched first.
    assert kinds.index("team") < kinds.index("about")
    assert {"team", "customers", "pricing"} <= set(kinds)
    assert metadata["page_types"] == sorted(set(kinds))
    assert any("sitemap" in url for url in fetcher.requests)


def test_sitemap_index_is_followed_exactly_one_level():
    sitemap_index = (
        '<?xml version="1.0"?><sitemapindex>'
        "<sitemap><loc>https://acme.com/sitemap-pages.xml</loc></sitemap>"
        "<sitemap><loc>https://evil.example/sitemap.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    child = (
        '<?xml version="1.0"?><urlset>'
        "<url><loc>https://acme.com/team</loc></url>"
        "</urlset>"
    )
    pages = {
        "https://acme.com": _page("https://acme.com", "<html><body>Acme</body></html>"),
        "https://acme.com/robots.txt": _page("https://acme.com/robots.txt", ""),
        "https://acme.com/sitemap.xml": _page("https://acme.com/sitemap.xml", sitemap_index),
        "https://acme.com/sitemap-pages.xml": _page("https://acme.com/sitemap-pages.xml", child),
        "https://acme.com/team": _page("https://acme.com/team", "<h1>Leadership</h1>"),
    }

    metadata, fetcher = _profile(Company(domain="acme.com", name="Acme"), pages)

    assert metadata["sitemap_url_count"] == 1
    assert "https://acme.com/team" in fetcher.requests
    # A sitemap entry on another host is never fetched.
    assert not any("evil.example" in url for url in fetcher.requests)


def test_page_kind_uses_path_then_title():
    assert site_profile._page_kind("https://acme.com/team") == "team"
    assert site_profile._page_kind("https://acme.com/who-we-are") == "about"
    assert site_profile._page_kind("https://acme.com/case-studies") == "case_studies"
    assert site_profile._page_kind("https://acme.com/our-plans", "Pricing") == "pricing"
    assert site_profile._page_kind("https://acme.com/blog/post") is None


# --- structured extraction -------------------------------------------------

def test_organization_schema_fields_land_in_the_ledger():
    company = Company(domain="acme.com", name="Acme")

    metadata, _fetcher = _profile(company, _single_page_site(_org_json_ld()))

    assert metadata["status"] == "ok"
    outcomes = company.research_outcomes
    assert outcomes["legal_name"]["value"] == "Acme Security Technologies, Inc."
    assert outcomes["legal_name"]["criterion"] == "company_legal_name"
    assert outcomes["founded_year"]["value"] == 2014
    assert outcomes["parent_company"]["value"] == "Acme Holdings"
    assert [
        (item["addressLocality"], item["addressRegion"])
        for item in outcomes["locations"]["value"]
    ] == [("Austin", "TX"), ("Denver", "CO")]
    for field in ("legal_name", "founded_year", "parent_company", "locations"):
        assert outcomes[field]["status"] == "accepted_and_mapped"
        assert outcomes[field]["verification"] == "official_site_fetch"
    evidence = [
        item for item in company.research_evidence
        if item.get("field") == "legal_name"
    ]
    assert evidence and evidence[0]["source_tier"] == 1


def test_customers_technology_and_profile_links_are_captured():
    company = Company(domain="acme.com", name="Acme")

    _profile(company, _single_page_site(_org_json_ld()))

    outcomes = company.research_outcomes
    assert outcomes["customers"]["value"] == ["Northwind", "Contoso"]
    assert outcomes["linkedin_url"]["value"] == (
        "https://www.linkedin.com/company/acme-security/"
    )
    # Technology is a fingerprint of the markup, not a verbatim claim, so it is
    # stored as informational evidence instead of a ledger value -- and as the
    # website's tooling, never as the company's technology stack.
    assert not [i for i in company.research_evidence if i.get("field") == "technology_stack"]
    stack = next(
        item for item in company.research_evidence
        if item.get("field") == "website_technology"
    )
    assert "WordPress" in stack["claim"]["technologies"]
    assert stack["source_tier"] == 1


def test_leadership_carries_bio_and_profile_url_when_the_node_has_them():
    person = {
        "@context": "https://schema.org",
        "@type": "Person",
        "name": "Alex Kim",
        "jobTitle": "Chief Executive Officer",
        "description": "Alex Kim has led Acme since 2014 and previously ran security at Northwind.",
        "url": "https://acme.com/team/alex-kim",
        "worksFor": {"@type": "Organization", "name": "Acme"},
    }
    html = (
        "<html><head><title>Leadership</title>"
        f'<script type="application/ld+json">{json.dumps(person)}</script>'
        "</head><body><h1>Leadership</h1></body></html>"
    )
    pages = {
        "https://acme.com": _page(
            "https://acme.com",
            "<html><body><a href=\"/team\">Team</a></body></html>",
        ),
        "https://acme.com/robots.txt": _page("https://acme.com/robots.txt", ""),
        "https://acme.com/team": _page("https://acme.com/team", html),
    }
    company = Company(domain="acme.com", name="Acme")

    _profile(company, pages)

    leadership = next(
        item for item in company.research_evidence if item.get("field") == "leadership"
    )
    person = leadership["claim"]["leadership"]
    assert person["name"] == "Alex Kim"
    assert person["title"] == "Chief Executive Officer"
    assert person["bio"].startswith("Alex Kim has led Acme")
    assert person["profile_url"] == "https://acme.com/team/alex-kim"


def test_products_come_from_structured_offers_only():
    offer = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "Acme",
        "makesOffer": [
            {"@type": "Offer", "itemOffered": {"@type": "Service", "name": "Identity review"}},
            {"@type": "Offer", "itemOffered": {"@type": "Service", "name": "Compliance automation"}},
        ],
    }
    company = Company(domain="acme.com", name="Acme")

    _profile(company, _single_page_site(json.dumps(offer)))

    assert company.research_outcomes["products"]["value"] == [
        "Identity review", "Compliance automation",
    ]


def test_a_list_fact_is_rejected_when_the_source_does_not_state_it():
    fact = site_profile._fact(
        "customers", ["Ghost Corp"], "https://acme.com/customers",
        "Trusted by\nNorthwind\nContoso", structured=True,
    )

    assert fact is None


# --- bounded, failure-tolerant crawling ------------------------------------

def test_a_failing_page_costs_only_itself():
    pages = {
        "https://acme.com": _page(
            "https://acme.com",
            "<html><head>"
            '<meta name="description" content="Acme provides identity security and '
            'compliance automation for mid-market companies.">'
            '<link rel="canonical" href="https://acme.com/">'
            "</head><body><a href=\"/team\">Team</a><a href=\"/about\">About</a>"
            "</body></html>",
        ),
        "https://acme.com/robots.txt": _page("https://acme.com/robots.txt", ""),
        "https://acme.com/team": _page("https://acme.com/team", "", status=500),
        "https://acme.com/about": _page("https://acme.com/about", "<h1>About Acme</h1>"),
    }
    company = Company(domain="acme.com", name="Acme")

    metadata, _fetcher = _profile(company, pages)

    assert metadata["status"] == "ok"
    assert company.description
    assert company.research_outcomes["description"]["status"] == "accepted_and_mapped"
    team_rows = [row for row in metadata["pages"] if row["url"].endswith("/team")]
    assert team_rows and team_rows[0]["status"] == 500


def test_robots_blocks_disallowed_pages_without_fetching_them():
    pages = {
        "https://acme.com": _page(
            "https://acme.com", "<html><body>Acme<a href=\"/team\">Team</a></body></html>",
        ),
        "https://acme.com/robots.txt": _page(
            "https://acme.com/robots.txt", "User-agent: *\nDisallow: /team\n",
        ),
        "https://acme.com/team": _page("https://acme.com/team", "<h1>Leadership</h1>"),
    }
    company = Company(domain="acme.com", name="Acme")

    metadata, fetcher = _profile(company, pages)

    assert "https://acme.com/team" not in fetcher.requests
    blocked = [row for row in metadata["pages"] if row["status"] == "blocked_by_robots"]
    assert blocked and blocked[0]["url"].endswith("/team")


def test_a_large_page_is_kept_as_a_bounded_prefix(monkeypatch):
    import httpx

    monkeypatch.setattr(
        site_profile.socket, "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    head = (
        '<html><head><title>Acme</title>'
        '<script type="application/ld+json">{"@type": "Organization", '
        '"legalName": "Acme Security Technologies, Inc."}</script></head><body>'
        '<a href="/team">Team</a>'
    )
    filler = "<p>filler</p>" * 400

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=(head + filler).encode(),
            headers={"content-type": "text/html; charset=utf-8"},
        )

    async def run():
        fetcher = site_profile.SafeSiteFetcher(transport=httpx.MockTransport(handler))
        try:
            return await fetcher.fetch("https://acme.com", max_bytes=len(head) + 40)
        finally:
            await fetcher.__aexit__(None, None, None)

    page = asyncio.run(run())

    assert page.status == 200
    assert page.truncated is True
    assert page.error == ""
    # The prefix still carries the structured data and the navigation.
    assert "Acme Security Technologies, Inc." in page.body
    assert site_profile._page_kind("https://acme.com/team") == "team"


def test_crawl_stops_at_the_page_budget():
    links = "".join(f'<a href="/page-{index}">Page {index}</a>' for index in range(40))
    pages = {
        "https://acme.com": _page("https://acme.com", f"<html><body>{links}</body></html>"),
        "https://acme.com/robots.txt": _page("https://acme.com/robots.txt", ""),
    }
    for index in range(40):
        url = f"https://acme.com/page-{index}"
        pages[url] = _page(url, f"<h1>Page {index}</h1>")

    metadata, _fetcher = _profile(Company(domain="acme.com", name="Acme"), pages)

    assert len([row for row in metadata["pages"] if row["status"] == 200]) <= site_profile.MAX_PAGES
