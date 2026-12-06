"""Phase 2: evidence integrity. Everything here is invented."""

from __future__ import annotations

import pytest

from csg.discovery import research, site_profile
from csg.discovery.site_profile import FetchedPage
from csg.models import Company
from csg.research_assessment_generation import _persona

MENU = ('<nav><div>Solutions</div><ul><li>Platform Overview</li><li>Demo Videos</li></ul></nav>'
        '<div class="mega-menu"><div>Services</div><div>Blog Library</div><div>Event Calendar</div></div>')
FOOTER = '<footer><div>Our Services</div><div>Privacy Centre</div><div>Cookie Choices</div></footer>'


def _pages(body: str, path: str = "/services"):
    return [FetchedPage(url=f"https://acme.example{path}", status=200, body=body, content_type="text/html")]


def test_menus_and_footers_are_not_services():
    assert site_profile._extract_services(_pages(f"<html>{MENU}<main><p>Hello.</p></main>{FOOTER}</html>")) is None


def test_services_stated_in_the_page_body_are_still_read():
    body = (f"<html>{MENU}<main><h2>Our Services</h2><ul><li>Managed data platforms</li>"
            "<li>Cloud migration delivery</li><li>Read more</li></ul></main>" + FOOTER + "</html>")
    fact = site_profile._extract_services(_pages(body))
    assert fact.value == "Managed data platforms; Cloud migration delivery"


@pytest.mark.parametrize("title,persona", [
    ("Director of Marketing", None), ("Directora Regional", None),
    ("CTO", "technical_executive"), ("Chief Information Officer", "technical_executive"),
    ("Director of Talent", "talent_hr_leader"), ("Head of HR", "talent_hr_leader"),
    ("Co-founder & CEO", "founder_ceo"), ("VP Engineering", "engineering_data_leader"),
])
def test_persona_matches_whole_words(title, persona):
    got = _persona(title)
    if persona is None:
        assert got not in ("technical_executive", "founder_ceo", "talent_hr_leader")
    else:
        assert got == persona


def _evidence(field, tier, confidence="high", url="https://news.example/a"):
    return {"field": field, "claim": {field: "x"}, "source_url": url, "source_tier": tier,
            "confidence": confidence, "evidence_type": "direct", "evidence_key": f"{field}-{tier}"}


def test_summary_separates_strong_from_weak_and_flags_a_parent():
    company = Company(domain="acme.example", name="Acme", research_evidence=[
        _evidence("industry", 2), _evidence("revenue", 4, "low"), _evidence("parent_company", 2)],
        research_outcomes={
            "industry": {"status": "accepted_and_mapped"},
            "revenue": {"status": "accepted_and_mapped"},
            "parent_company": {"status": "accepted_and_mapped", "value": "Bigger Holdings"}})
    summary = research.enrichment_completeness(company)
    assert "industry" in summary["strong_fields"] and "revenue" in summary["weak_fields"]
    assert summary["counts"]["strong_evidence"] == 1 and summary["counts"]["weak_evidence"] == 1
    assert summary["counts"]["verified"] == 2                       # unchanged meaning
    assert summary["ownership_flag"]["parent_company"] == ["Bigger Holdings"]
