"""Phase 2 -- the fact sheet: what a draft may state about a company, built only from what Outreach already holds.

Pure functions over an ``ImportedProspect``; no database, no model, no network, and no Research change.
"""

from __future__ import annotations

from datetime import datetime, timezone

from outreach import context
from outreach.models import ImportedProspect

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def _prospect(**kw):
    base = dict(research_domain="northwind.io", name="Northwind", industry="Logistics software", region="US",
                description="Northwind builds route-optimization software for freight carriers.",
                contact_name="Dana Lee", contact_email="dana@northwind.io", contact_position="Head of Talent Acquisition",
                hiring_signal="confirmed")
    base.update(kw)
    return ImportedProspect(**base)


def _posting(title, **kw):
    return {"title": title, **kw}


# --- facts -----------------------------------------------------------------------------------------------

def test_the_description_industry_and_region_become_numbered_facts():
    sheet = context.build(_prospect(), now=NOW)
    assert [f.id for f in sheet.facts] == ["F1", "F2", "F3"]
    assert sheet.facts[0].text.startswith("What Northwind does: Northwind builds route-optimization")
    assert "Industry: Logistics software" in sheet.facts[1].text


def test_a_long_description_is_capped_without_cutting_a_word():
    sheet = context.build(_prospect(description="Northwind builds software for carriers. " * 40), now=NOW)
    text = sheet.facts[0].text
    assert len(text) <= context.MAX_DESCRIPTION_CHARS + 40 and text.endswith("…")


def test_html_in_company_text_is_removed():
    sheet = context.build(_prospect(description="<p>We&nbsp;build <b>routing</b> tools &amp; maps.</p>"), now=NOW)
    assert "<" not in sheet.facts[0].text and "routing" in sheet.facts[0].text and "&amp;" not in sheet.facts[0].text


def _company(**fields):
    return {"company": fields}


def test_profile_fields_need_a_source_link_and_a_reported_method():
    raw = _company(
        business_category={"value": "Freight tech", "url": "https://a.example", "method": "reported", "confidence": "medium"},
        headquarters={"value": "Austin, TX", "url": "https://a.example", "method": "estimated", "confidence": "high"},
        employee_count={"value": 500, "url": None, "method": "reported", "confidence": "high"},
        funding={"value": "$40M", "url": "https://a.example", "method": "reported", "confidence": "high"})
    texts = [f.text for f in context.build(_prospect(raw_prospect=raw), now=NOW).facts]
    assert "Business category: Freight tech" in texts
    assert "Headquarters: Austin, TX" in texts                         # estimated but high confidence + a link
    assert not any("Headcount" in t for t in texts)                    # no source link
    assert not any("$40M" in t or "unding" in t for t in texts)        # funding is never offered as a fact


def test_a_headcount_band_is_stated_as_a_band_not_a_number():
    raw = _company(employee_count={"value": 500, "range": {"min": 500, "max": 999}, "url": "https://a.example",
                                   "method": "reported"})
    texts = [f.text for f in context.build(_prospect(raw_prospect=raw), now=NOW).facts]
    assert "Headcount: 500-999 employees" in texts


def test_research_flagged_weak_contributes_no_profile_facts():
    raw = {"handoff": {"review_required": True},
           **_company(headquarters={"value": "Austin, TX", "url": "https://a.example", "method": "reported"})}
    sheet = context.build(_prospect(raw_prospect=raw), now=NOW)
    assert sheet.weak_research and not any("Headquarters" in f.text for f in sheet.facts)
    assert sheet.facts and sheet.facts[0].text.startswith("What Northwind does")


def test_job_intelligence_adds_counts_and_technologies():
    raw = _company(research_outcomes={"_job_intelligence": {
        "open_roles": 7, "technologies": [{"name": "Kubernetes", "postings": 3}, {"name": "AWS", "postings": 2}]}})
    sheet = context.build(_prospect(raw_prospect=raw), now=NOW)
    texts = [f.text for f in sheet.facts]
    assert "7 open roles found on the company's own job sources" in texts
    assert any("Kubernetes, AWS" in t for t in texts) and sheet.technologies == ("Kubernetes", "AWS")


def test_nothing_known_means_no_substance():
    sheet = context.build(ImportedProspect(research_domain="x.io"), now=NOW)
    assert not sheet.has_substance and sheet.facts == [] and sheet.roles == []


def test_the_sheet_is_deterministic():
    p = _prospect(open_reqs=[_posting("Data Engineer", description="Build pipelines with Spark.")])
    a, b = context.build(p, now=NOW), context.build(p, now=NOW)
    assert a.render() == b.render() and context.fingerprint(a) == context.fingerprint(b)


# --- roles -----------------------------------------------------------------------------------------------

def test_roles_rank_own_page_then_practice_area_then_description():
    postings = [
        _posting("Office Manager"),
        _posting("Data Engineer", description="Build pipelines.", practice_area="Data Engineering"),
        _posting("Platform Engineer", url_kind="job", description="Run clusters."),
        _posting("QA Analyst", practice_area="Product/PM/BA/QA"),
    ]
    roles = context.build_roles(postings, now=NOW)
    assert [r.title for r in roles] == ["Platform Engineer", "Data Engineer", "QA Analyst"]
    assert [r.id for r in roles] == ["R1", "R2", "R3"] and roles[0].own_page


def test_near_duplicate_titles_are_merged():
    roles = context.build_roles([_posting("Senior Platform Engineer"), _posting("Sr. Platform Engineer"),
                                 _posting("Platform Engineer II"), _posting("Data Engineer")], now=NOW)
    assert [r.title for r in roles] == ["Senior Platform Engineer", "Data Engineer"]


def test_a_search_lead_no_employer_page_confirmed_is_never_a_role():
    roles = context.build_roles([_posting("Staff Engineer", source="web_search"), _posting("", description="x"),
                                 _posting("Data Engineer", source="ats")], now=NOW)
    assert [r.title for r in roles] == ["Data Engineer"]


def test_at_most_three_roles_are_kept():
    roles = context.build_roles([_posting(f"Role {chr(65 + i)} Engineer {i}") for i in range(8)], now=NOW)
    assert len(roles) == context.MAX_ROLES


def test_role_age_and_details():
    roles = context.build_roles([_posting("Data Engineer", location="Remote", employment_type="Full-time",
                                          posted_at="2026-09-09T00:00:00Z", delivery_fit="us_onshore")], now=NOW)
    r = roles[0]
    assert r.age_days == 100 and r.location == "Remote" and r.employment_type == "Full-time" and r.delivery_fit == "us_onshore"


def test_an_unreadable_date_is_no_age():
    assert context.build_roles([_posting("A Engineer", posted_at="not a date")], now=NOW)[0].age_days is None
    assert context.build_roles([_posting("A Engineer", posted_at="2099-01-01T00:00:00Z")], now=NOW)[0].age_days is None


# --- excerpts --------------------------------------------------------------------------------------------

DESCRIPTION = (
    "<p>About us: we are a mission-driven company. You will run our Kubernetes clusters on AWS and improve deployment "
    "reliability across teams. We offer comprehensive health benefits, a 401(k) and unlimited PTO. The base pay range is "
    "$150,000 to $190,000. Work with Terraform to automate infrastructure for every service we ship. Northwind is an equal "
    "opportunity employer and does not discriminate on the basis of veteran status. Apply now to join our team!</p>")


def test_the_excerpt_keeps_the_work_and_drops_benefits_pay_and_eeo():
    text = context.excerpt(DESCRIPTION)
    assert "Kubernetes clusters on AWS" in text and "Terraform" in text
    for noise in ("401", "PTO", "$150,000", "equal opportunity", "veteran", "Apply now", "About us"):
        assert noise not in text


def test_the_excerpt_is_capped():
    long = " ".join(f"You will build service number {i} for our customers every single day." for i in range(40))
    assert len(context.excerpt(long, 200)) <= 201 and context.excerpt("") == "" and context.excerpt(None) == ""


def test_technologies_are_read_from_a_closed_vocabulary():
    found = context.technologies_in("We run python and Kubernetes on AWS; spring is lovely; Spring Boot services.")
    assert found == ["Python", "Spring", "AWS", "Kubernetes"]
    assert context.technologies_in("goal-oriented, go-getter") == []


def test_role_technologies_come_from_its_own_text():
    r = context.build_roles([_posting("Platform Engineer", description="Run Kubernetes on AWS with Terraform.")], now=NOW)[0]
    assert set(r.technologies) == {"AWS", "Kubernetes", "Terraform"}


# --- analyst notes, hiring signal, contact -----------------------------------------------------------------

def test_research_interpretation_is_left_out_of_the_sheet():
    """pain_summary / recommended_angle record no evidence, so a draft never sees them."""
    sheet = context.build(_prospect(pain_summary="They are scaling fast with Rust.", recommended_angle="Lead with speed."),
                          now=NOW)
    assert sheet.analyst_notes == []
    assert "scaling fast with Rust" not in sheet.render() and "Lead with speed" not in sheet.render()


def test_unknown_hiring_signal_never_reads_as_not_hiring():
    sheet = context.build(_prospect(hiring_signal="unknown"), now=NOW)
    assert "does NOT mean they are not hiring" in sheet.render()
    none_confirmed = context.build(_prospect(hiring_signal="confirmed"), now=NOW)
    assert "no open roles are listed" in none_confirmed.render()


def test_first_name_is_computed_in_code():
    assert context.first_name(_prospect(contact_name="Dana Lee")) == "Dana"
    assert context.first_name(_prospect(contact_name="Dr. Priya Raman")) == "Priya"
    assert context.first_name(_prospect(contact_name="dana lee")) == "Dana"
    assert context.first_name(_prospect(contact_name="J")) == ""
    assert context.first_name(_prospect(contact_name="")) == ""
    assert context.first_name(_prospect(contact_name="1234 Support")) == ""


def test_the_contact_role_comes_from_the_recipient_rules():
    assert context.build(_prospect(), now=NOW).contact_role == "talent"
    assert context.build(_prospect(contact_position="Benefits Manager"), now=NOW).contact_role != "talent"
    assert context.build(_prospect(contact_position=None), now=NOW).contact_role == "unknown"


def test_the_rendered_sheet_shows_roles_with_their_details():
    sheet = context.build(_prospect(open_reqs=[_posting(
        "Senior Platform Engineer", location="Austin, TX", employment_type="Full-time", url_kind="job",
        posted_at="2026-09-09T00:00:00Z", description="You will run Kubernetes clusters on AWS for every team.")]), now=NOW)
    out = sheet.render()
    assert "R1. Senior Platform Engineer (Austin, TX; Full-time; open about 100 days)" in out
    assert "From the job description: You will run Kubernetes clusters on AWS" in out
