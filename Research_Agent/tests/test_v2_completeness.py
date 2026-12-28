"""v2: script-drawn pages, full field coverage and recovery of unsourced answers. No network or model."""

from __future__ import annotations

import asyncio

from csg import js_render
from csg.discovery import pipeline_v2, rendered_pages, site_profile
from csg.models import Company

from test_pipeline_v2 import ABOUT, HQ, SENTENCE, environment, field, page, run  # noqa: F401  (autouse fixture)

MENU = "".join(f"<li>{item}</li>" for item in ("Solutions", "Order Management", "About Us", "Careers"))


def site_page(url, body=""):
    html = f"<html><body><ul>{MENU}</ul>{body}<script>draw()</script></body></html>"
    return site_profile.FetchedPage(url=url, status=200, body=html)


def site(*extra):
    def text(topic):
        return "<p>" + f"Northwind {topic} helps warehouse teams plan and track their weekly work. " * 6 + "</p>"

    pages = [site_page("https://northwind.com/", text("home")), site_page("https://northwind.com/about", text("story")),
             site_page("https://northwind.com/product", text("planner")), *extra]
    return site_profile.SiteRead(metadata={}, home=pages[0], pages=list(pages), crawl_domain="northwind.com")


class Browser:
    def __init__(self, html):
        self.html, self.asked = html, []

    async def render(self, url):
        self.asked.append(url)
        if self.html is None:
            return js_render.Rendered(js_render.TIMEOUT)
        return js_render.Rendered(js_render.RENDERED, html=self.html, final_url=url, status=200)


DRAWN = f"<html><body><ul>{MENU}</ul><p>{'Jane Roe, Chief Executive Officer of Northwind. ' * 8}</p></body></html>"


def test_a_menu_only_page_is_drawn_and_replaced():
    read = site(site_page("https://northwind.com/leadership"), site_page("https://northwind.com/privacy"))
    browser = Browser(DRAWN)
    report = asyncio.run(rendered_pages.complete(read, renderer=browser))
    assert browser.asked == ["https://northwind.com/leadership"]      # never legal pages, never readable ones
    assert report == {"rendered": ["https://northwind.com/leadership"], "incomplete": []}
    assert "Jane Roe" in read.pages[3].body and len(read.pages) == 5


def test_a_page_that_cannot_be_drawn_is_reported_incomplete():
    for browser in (Browser(None), Browser(site_page("u").body)):
        read = site(site_page("https://northwind.com/leadership"))
        report = asyncio.run(rendered_pages.complete(read, renderer=browser))
        assert report == {"rendered": [], "incomplete": ["https://northwind.com/leadership"]}
        assert "Jane Roe" not in read.pages[3].body


def test_with_no_browser_nothing_changes(monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER", "false")
    read = site(site_page("https://northwind.com/leadership"))
    before = list(read.pages)
    report = asyncio.run(rendered_pages.complete(read))
    assert read.pages == before and report["incomplete"] == ["https://northwind.com/leadership"]


def asked_in(call):
    return call["prompt"].split("Research and return ONLY these fields:")[1].split("The recent_changes array")[0]


def test_the_search_asks_for_every_open_field(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ)
    for name in ("investors", "founded_year", "business_model", "target_customers", "total_funding"):
        assert name in asked_in(calls[1])
    assert company.research_outcomes["_v2"]["not_searched"] == []


def test_hiring_fields_are_asked_right_after_scoring_fields():
    fields = pipeline_v2.all_fields()
    chosen = pipeline_v2.search_fields(Company(domain="northwind.com"), fields, 8)
    assert chosen[:6] == pipeline_v2.CRITICAL_FIELDS
    assert set(chosen[6:]) <= set(pipeline_v2.HIRING_FIELDS)


def test_an_unsourced_value_gets_one_targeted_search_and_is_kept(monkeypatch):
    company, calls = run(monkeypatch, extraction=HQ, documents=[page("Northwind sells tea.")])
    assert len(calls) == 3                                     # extraction, search, one recovery
    recovery = calls[2]
    assert "returned no source records" in recovery["prompt"]
    assert "headquarters" in asked_in(recovery) and "investors" not in asked_in(recovery)
    assert SENTENCE not in recovery["prompt"] and ABOUT + "\n" not in recovery["prompt"]   # earlier answer not shown
    # The second search found nothing: the earlier answer is still there, still unverified.
    assert (field(company)["status"], field(company)["verification"]) == ("accepted_and_mapped", "model_reported")
    assert company.headquarters.value["city"] == "Austin"


def test_verified_values_are_not_recovered(monkeypatch):
    _company, calls = run(monkeypatch, extraction=HQ)
    assert len(calls) == 2


def test_the_cost_cap_stops_recovery(monkeypatch):
    monkeypatch.setenv("RESEARCH_MAX_USD_PER_COMPANY", "0.20")
    company, calls = run(monkeypatch, extraction=HQ, documents=[page("Northwind sells tea.")])
    assert len(calls) == 2
    assert {"stage": "recover", "why": "cost_cap"} in company.research_outcomes["_v2"]["skipped"]
    assert company.headquarters.value["city"] == "Austin"
