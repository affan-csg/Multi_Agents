"""Drafts are about technology openings only, and say something a company in particular would recognise."""

from __future__ import annotations

from datetime import datetime, timezone

from outreach import context, draft_quality as dq, personalize, positioning, verified
from outreach.config import load_config
from outreach.models import ImportedProspect

CFG = load_config()
NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)
SIG = personalize._sender_signature(CFG)


def posting(title, **kw):
    return {"title": title, "location": "Atlanta, GA", "delivery_fit": "US", "source": "careers_page",
            "url_kind": "job", "posted_at": "2026-11-27T00:00:00Z", **kw}


SALES = [posting("Account Executive Mid-Market - Los Angeles", practice_area="non_tech_ops"),
         posting("Sales Development Representative"), posting("General Manager US")]


def prospect(postings, **kw):
    return ImportedProspect(research_domain="acme.example", name="Acme", contact_name="Mariel Doe",
                            hiring_signal="confirmed", open_reqs=postings, **kw)


def codes(p, body_line):
    body = (f"Hi Mariel,\n\n{body_line}\n\nCSG is a US talent delivery firm specialised in technology and AI hiring.\n\n"
            f"Would a short intro call be worthwhile?\n\nBest,\n{SIG}")
    report = dq.evaluate(CFG, p, "A question about your hiring", body, sheet=context.build(p, now=NOW),
                         guide=positioning.load())
    return {i.code for i in report.issues}


def test_the_draft_from_the_end_to_end_run_is_now_rejected():
    found = codes(prospect(SALES),
                  "Your Account Executive Mid-Market role in Culver City has been open for about 31 days. Mid-market sales "
                  "searches often require steady direct sourcing to engage candidates who are already producing results and "
                  "not actively reviewing job boards.")
    assert {"irrelevant_role", "generic_language"} <= found
    assert dq.is_unresolved("error", "irrelevant_role")


def test_hiring_for_a_function_outside_technology_is_rejected_however_it_is_worded():
    for line in ("How are you covering sales hiring this quarter?", "I saw the account executive openings.",
                 "Your sales development representative search caught my eye."):
        assert "irrelevant_role" in codes(prospect(SALES), line), line


def test_a_technology_role_is_offered_and_passes():
    p = prospect(SALES + [posting("Senior Data Engineer", practice_area="data_engineering")])
    assert [r.title for r in context.build(p, now=NOW).roles] == ["Senior Data Engineer"]
    assert "irrelevant_role" not in codes(p, "Your Senior Data Engineer opening in Atlanta has been open about 31 days.")


def test_the_role_qualification_chose_leads_without_its_wording_reaching_the_draft():
    postings = [posting("Backend Engineer"), posting("Senior Platform Engineer - Atlanta")]
    p = prospect(postings, recommended_angle="Position direct hire around the Senior Platform Engineer search; they are desperate.",
                 pain_summary="Hiring is in crisis.")
    sheet = context.build(verified.view(p), now=NOW)          # as drafting does: viewed once, then viewed again
    assert [r.title for r in sheet.roles] == ["Senior Platform Engineer - Atlanta", "Backend Engineer"]
    text = sheet.render()
    assert "Qualification picked the opening R1" in text
    assert "desperate" not in text and "crisis" not in text


def test_the_template_names_only_technology_roles_and_confirmed_services():
    body = personalize._fallback_template(prospect(SALES + [posting("DevOps Engineer")]), SIG).body
    assert "DevOps Engineer" in body and "Account Executive" not in body
    assert positioning.load().mentioned_unconfirmed(body, supported_by="DevOps Engineer") == []
    assert "embedded" not in body and "faster" not in body


def test_openings_outside_technology_are_not_reported_as_no_openings():
    p = prospect(SALES, description="Acme builds payment software for restaurants.",
                 raw_prospect={"field_support": {"description": True}})
    sheet = context.build(p, now=NOW)
    assert sheet.roles == [] and sheet.other_openings
    assert "outside technology hiring" in sheet.render()
    assert "unsupported_hiring_claim" in codes(p, "I see you are not currently hiring for your payment software.")


def test_roles_follow_the_icp_practice_areas_by_title_alone():
    technical = ["AI Engineer", "Data Analyst", "Platform Engineer", "Technical Product Manager", "IT Project Manager",
                 "Technical Program Manager", "Scrum Master", "Business Analyst", "Business Systems Analyst", "GRC Analyst",
                 "Penetration Tester", "Systems Administrator", "Head of Data", "Full Stack Lead", "CISO"]
    # Hybrids of go-to-market, operations or another engineering discipline are not technology hiring.
    other = ["Senior Revenue Systems Manager", "Revenue Operations Manager", "GTM Engineer", "Sales Engineer",
             "Customer Success Engineer", "Developer Marketing Manager", "Salesforce Administrator", "Solutions Consultant",
             "Electrical Engineer", "Construction Project Manager", "Desktop Support Technician", "Office Manager"]
    assert [t for t in technical if not context.is_relevant({"title": t})] == []
    assert [t for t in other if context.is_relevant({"title": t})] == []
    assert not context.is_relevant({"title": "Office Manager", "practice_area": "cloud"})
