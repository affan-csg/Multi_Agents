"""Role selection for the fact sheet: technical openings in CSG's confirmed US / LATAM pools come before marketing, sales and
content openings, without raising the three-role limit and without ever inventing a role.

Offline and deterministic. The Fullstory fixture mirrors the cached order of its postings, in which three unrelated roles
(marketing, sales, content) used to fill the whole sheet and push the Bogota backend role out.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from outreach import context, draft_quality as dq, positioning
from outreach.config import load_config
from outreach.models import ImportedProspect

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
CFG = load_config()
SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"


def posting(title, location, fit, area, posted, desc="", **kw):
    base = {"title": title, "location": location, "delivery_fit": fit, "practice_area": area, "posted_at": posted,
            "url_kind": "job", "source": "ats", "employment_type": "FullTime", "description": desc}
    base.update(kw)
    return base


# The cached order of Fullstory's postings (Research's order, unchanged).
FULLSTORY = [
    posting("Solutions Consultant", "Atlanta", "US", None, "2026-09-24T14:00:00Z", "This is a hybrid position in our Atlanta office."),
    posting("Developer Marketing Manager, AI Builders", "San Francisco", "LATAM", "ai_ml", "2026-09-11T14:57:32Z",
            "BE THE VOICE OF FULLSTORY TO AI BUILDERS AND DEVELOPERS across our channels."),
    posting("Account Executive, Strategic", "Remote - US", "US", "non_tech_ops", "2026-09-17T21:44:43Z",
            "Fullstory's behavioral data is becoming core infrastructure for how customers build products."),
    posting("Sales Development Representative", "Atlanta", "US", None, "2026-10-01T02:11:04Z", "Prospect into new accounts."),
    posting("Senior Manager, Content", "Atlanta", "US", "non_tech_ops", "2026-10-21T18:52:53Z",
            "Reporting to the VP, Brand, you will lead Fullstory's content strategy and shape how we tell our technical story."),
    posting("Account Executive, Enterprise, EMEA", "London", "US", "non_tech_ops", "2026-10-28T16:30:45Z", "Own the EMEA pipeline."),
    posting("Staff Software Engineer, Backend", "Bogotá, Colombia", "LATAM", "software_dev", "2026-11-02T14:58:11Z",
            "This role can be performed remotely anywhere within Bogotá, Colombia. As our Staff Software Engineer on the "
            "Guides & Surveys team you will help our customers guide, survey, and engage their users in real time. You will "
            "own the back-end service that stores user progress, guides, and survey data."),
    posting("Data Engineer", "Atlanta", "US", "data_engineering", "2026-12-01T20:10:58Z",
            "Build and operate data pipelines that pull data from third-party systems into BigQuery."),
    posting("Staff Customer Solutions Engineer, Strategic Accounts", "Atlanta", "US", "software_dev", "2026-11-05T21:46:17Z",
            "You will own 8-12 of our largest customers and run proofs of value."),
    posting("Account Executive, Growth (APAC)", "Australia", "US", "non_tech_ops", "2026-11-24T19:09:39Z", "Own the APAC pipeline."),
]


def titles(roles):
    return [r.title for r in roles]


def fullstory_prospect(**kw):
    base = dict(research_domain="fullstory.com", name="Fullstory", industry="Enterprise Software", region="GA",
                description="Fullstory automatically captures every user interaction, giving teams the context to spot problems.",
                contact_name="Fullstory Talent Acquisition Team", contact_email="talent@fullstory.com",
                contact_position="Talent Acquisition / Recruiting Team", hiring_signal="confirmed", open_reqs=FULLSTORY)
    base.update(kw)
    return ImportedProspect(**base)


# --- 1. the Fullstory case ------------------------------------------------------------------------------------

def test_the_bogota_backend_role_is_in_the_sheet_although_unrelated_roles_come_first():
    roles = context.build_roles(FULLSTORY, now=NOW)
    assert titles(roles)[:2] == ["Staff Software Engineer, Backend", "Data Engineer"]
    assert roles[0].location == "Bogotá, Colombia" and roles[0].delivery_fit == "LATAM" and roles[0].own_page
    assert "Guides & Surveys" in roles[0].excerpt


def test_the_limit_is_still_three_and_the_rest_are_not_added():
    sheet = context.build(fullstory_prospect(), now=NOW)
    assert len(sheet.roles) == context.MAX_ROLES == 3
    assert "Staff Software Engineer, Backend" in sheet.render() and "Account Executive, Growth (APAC)" not in sheet.render()


def test_a_customer_facing_engineer_and_a_developer_marketing_role_are_not_technical_searches():
    assert context._relevance(FULLSTORY[1]) == 2          # Developer Marketing Manager (Research tagged it ai_ml / LATAM)
    assert context._relevance(FULLSTORY[8]) == 2          # Staff Customer Solutions Engineer
    assert context._relevance(FULLSTORY[6]) == 0 and context._relevance(FULLSTORY[7]) == 0


# --- 2 and 3. prioritisation, and no displacement ----------------------------------------------------------------------

def test_technical_roles_in_the_confirmed_pools_come_before_technical_roles_outside_them_and_before_the_rest():
    postings = [
        posting("Account Executive", "Austin, TX", "US", None, "2026-11-01T00:00:00Z"),
        posting("Backend Engineer", "Lahore, Pakistan", "Pakistan", "software_dev", "2026-11-01T00:00:00Z"),
        posting("Brand Designer", "Austin, TX", "US", None, "2026-11-01T00:00:00Z"),
        posting("DevOps Engineer", "Medellín, Colombia", "LATAM", "devops", "2026-11-01T00:00:00Z"),
        posting("Data Engineer", "Austin, TX", "US", "data_engineering", "2026-11-01T00:00:00Z"),
    ]
    assert titles(context.build_roles(postings, max_roles=5, now=NOW)) == [
        "DevOps Engineer", "Data Engineer", "Backend Engineer", "Account Executive", "Brand Designer"]


def test_unrelated_roles_never_displace_relevant_ones_at_the_limit():
    postings = ([posting(t, "Austin, TX", "US", None, "2026-09-01T00:00:00Z") for t in
                 ("Account Executive", "Senior Manager, Content", "Marketing Operations Manager", "Sales Engineer")]
                + [posting(f"{n} Engineer", "Austin, TX", "US", "software_dev", "2026-11-01T00:00:00Z")
                   for n in ("Backend", "Platform", "Data")])
    assert titles(context.build_roles(postings, now=NOW)) == ["Backend Engineer", "Platform Engineer", "Data Engineer"]


def test_a_roles_own_page_still_beats_relevance_so_the_grounding_preference_holds():
    postings = [posting("Backend Engineer", "Austin, TX", "US", "software_dev", "2026-11-01T00:00:00Z", url_kind="listing"),
                posting("Account Executive", "Austin, TX", "US", None, "2026-11-01T00:00:00Z", url_kind="job")]
    assert titles(context.build_roles(postings, now=NOW)) == ["Account Executive", "Backend Engineer"]


def test_a_missing_delivery_fit_does_not_count_against_a_technical_role():
    assert context._relevance({"title": "Backend Engineer"}) == 0
    assert context._relevance({"title": "Backend Engineer", "delivery_fit": "Unknown"}) == 0
    assert context._relevance({"title": "Backend Engineer", "delivery_fit": "Other"}) == 1


# --- 4. no technical roles: nothing changes -------------------------------------------------------------------------

def test_without_technical_roles_the_order_is_the_old_one():
    postings = [posting("Office Manager", "Austin, TX", "US", None, "2026-11-01T00:00:00Z", url_kind="listing"),
                posting("Account Executive", "Austin, TX", "US", "non_tech_ops", "2026-11-01T00:00:00Z", desc="Own a patch."),
                posting("Senior Manager, Content", "Austin, TX", "US", None, "2026-11-01T00:00:00Z"),
                posting("Controller", "Austin, TX", "US", "non_tech_ops", "2026-11-01T00:00:00Z")]
    assert {context._relevance(p) for p in postings} == {2}
    assert titles(context.build_roles(postings, now=NOW)) == ["Account Executive", "Controller", "Senior Manager, Content"]


def test_fewer_roles_than_the_limit_are_all_kept_and_nothing_is_dropped_for_relevance():
    roles = context.build_roles([posting("Account Executive", "Austin, TX", "US", None, "2026-11-01T00:00:00Z")], now=NOW)
    assert titles(roles) == ["Account Executive"]


# --- 5. nothing is invented --------------------------------------------------------------------------------------------

def test_every_selected_role_is_a_stored_posting_with_its_own_wording_location_and_age():
    sheet = context.build(fullstory_prospect(), now=NOW)
    stored = {p["title"]: p for p in FULLSTORY}
    for role in sheet.roles:
        source = stored[role.title]
        assert role.location == source["location"] and role.delivery_fit == source["delivery_fit"]
        assert role.age_days == (NOW - datetime.fromisoformat(source["posted_at"].replace("Z", "+00:00"))).days
        assert role.own_page is True
    assert sheet.roles[0].age_days == 45 and sheet.roles[0].age_phrase() == "open about 45 days"


def test_a_search_lead_is_still_never_a_role_however_relevant_it_looks():
    leads = [posting("Staff Software Engineer, Backend", "Austin, TX", "US", "software_dev", "2026-11-01T00:00:00Z", source="web_search")]
    assert titles(context.build_roles(leads, now=NOW)) == []
    mixed = leads + [posting("Account Executive", "Austin, TX", "US", None, "2026-11-01T00:00:00Z")]
    assert titles(context.build_roles(mixed, now=NOW)) == ["Account Executive"]


def test_the_sheet_states_no_urgency_or_need_the_research_did_not_record():
    text = context.build(fullstory_prospect(), now=NOW).render().lower()
    for invented in ("urgent", "struggling", "difficult to fill", "hard to fill", "growing fast", "must hire"):
        assert invented not in text


def test_selection_is_deterministic():
    a, b = context.build(fullstory_prospect(), now=NOW), context.build(fullstory_prospect(), now=NOW)
    assert a.render() == b.render() and context.fingerprint(a) == context.fingerprint(b)


# --- the Fullstory email against the fixed sheet ---------------------------------------------------------------------------

PROPOSED_SUBJECT = "Supporting Fullstory’s Engineering Hiring"
PROPOSED_BODY = (
    "Hello Fullstory Talent Acquisition Team,\n\n"
    "I noticed Fullstory is hiring a Staff Software Engineer, Backend in Bogotá, Colombia, on the Guides & Surveys team. "
    "CSG (Career Source Group) is a US talent delivery firm specialised in technology and AI hiring, and a senior backend "
    "search like this is where our LATAM nearshore sourcing could be a natural fit.\n\n"
    "If engineering roles in the US are on your list too, our US onshore sourcing could support those searches. "
    "We can work on a direct-hire, contract or contract-to-hire basis, depending on what each role needs.\n\n"
    "Could you connect me with the recruiter responsible for engineering hiring or external staffing partnerships?\n\n"
    f"Best regards,\n\n{SIG}")


def test_the_fullstory_email_has_no_errors_and_no_weak_personalization_warning_on_the_default_sheet():
    p = fullstory_prospect()
    report = dq.evaluate(CFG, p, PROPOSED_SUBJECT, PROPOSED_BODY, sheet=context.build(p, now=NOW), guide=positioning.load())
    assert report.issues == [], [i.as_dict() for i in report.issues]


def test_before_the_fix_the_same_email_was_flagged_as_weakly_personalised():
    """The three-role sheet of the old ranking (the first three cached roles) cannot support a sentence about the Bogota role."""
    p = fullstory_prospect()
    old_sheet = context.build(fullstory_prospect(open_reqs=FULLSTORY[:3]), now=NOW)
    report = dq.evaluate(CFG, p, PROPOSED_SUBJECT, PROPOSED_BODY, sheet=old_sheet, guide=positioning.load())
    assert "weak_personalization" in {i.code for i in report.issues}


@pytest.mark.parametrize("sentence, code", [
    ("Your Atlanta Data Engineer opening has been open for 400 days.", "unsupported_number"),
    ("Fullstory is not currently hiring engineers in Bogotá.", "unsupported_hiring_claim"),
    ("The Rust and Terraform stack stands out.", "unsupported_technology"),
    ("We also place engineers from our Pakistan offshore team.", "unconfirmed_service"),
])
def test_the_fixed_sheet_still_rejects_unsupported_statements(sentence, code):
    p = fullstory_prospect()
    body = PROPOSED_BODY.replace("Could you connect me", sentence + "\n\nCould you connect me")
    report = dq.evaluate(CFG, p, PROPOSED_SUBJECT, body, sheet=context.build(p, now=NOW), guide=positioning.load())
    assert code in {i.code for i in report.issues}


# --- scientist and support-engineer titles (found on the Pindrop campaign card) --------------------------------------------
# Pindrop's cached postings, in Research's order. Its AI/ML research roles and its production-support engineer used to lose
# to marketing, finance and partner roles because "scientist" was only technical after "data" and "support" demoted any title.

PINDROP = [
    posting("Director of Demand Generation (EMEA)", "EMEA", "Pakistan", "non_tech_ops", "2026-11-11T00:00:00Z"),
    posting("GTM Strategic Finance Manager", "US - Remote", None, "non_tech_ops", "2026-07-24T00:00:00Z"),
    posting("Partner Alliance Manager", "US-Remote", None, None, "2026-11-20T00:00:00Z"),
    posting("Production Support Engineer (8 am - 5 pm ET)", "US - Remote", "Pakistan", "software_dev", "2026-11-25T00:00:00Z"),
    posting("Research Scientist (Future)", "US - Remote; US-Remote", None, "ai_ml", "2026-10-01T00:00:00Z"),
    posting("Research Scientist II - Deepfake Detection & Authentication", "US - Remote; US-Remote", None, "ai_ml", "2026-11-01T00:00:00Z"),
    posting("Revenue Operations Technology Manager", "US - Remote", None, "non_tech_ops", "2026-12-01T00:00:00Z"),
    posting("Senior Director of Product Marketing", "US - Remote", "US", "non_tech_ops", "2026-12-02T00:00:00Z"),
    posting("Senior Engineer, Cloud Operations (Contract Position)", "Ukraine - Remote", None, "cloud", "2026-10-20T00:00:00Z"),
]


@pytest.mark.parametrize("title,expected", [
    ("Research Scientist II - Deepfake Detection & Authentication", 0),
    ("Applied Scientist, Fraud", 0),
    ("Data Scientist", 0),
    ("Production Support Engineer (8 am - 5 pm ET)", 0),
    ("Customer Support Engineer", 2),                 # customer-facing: still demoted
    ("Sales Support Engineer", 2),
    ("Director of Demand Generation (EMEA)", 2),
    ("Partner Alliance Manager", 2),
])
def test_scientist_and_support_engineer_titles_are_classified_by_their_own_words(title, expected):
    assert context._relevance({"title": title, "delivery_fit": None}) == expected


def test_pindrops_ai_and_engineering_roles_reach_the_sheet_ahead_of_marketing_finance_and_partner_roles():
    sheet = context.build(ImportedProspect(research_domain="pindrop.com", name="Pindrop", industry="Cybersecurity",
                                           description="Pindrop delivers identity verification across voice and digital channels.",
                                           hiring_signal="confirmed", open_reqs=PINDROP), now=NOW)
    shown = titles(sheet.roles)
    assert len(shown) == context.MAX_ROLES == 3
    assert "Senior Engineer, Cloud Operations (Contract Position)" in shown
    assert any(t.startswith("Research Scientist") for t in shown)
    assert not any(w in " ".join(shown) for w in ("Demand Generation", "Finance", "Partner", "Marketing"))


def test_a_technical_role_research_placed_outside_the_pools_still_ranks_below_the_rest_of_the_technical_roles():
    order = titles(context.build(ImportedProspect(research_domain="pindrop.com", name="Pindrop", industry="Cybersecurity",
                                                  description="Pindrop delivers identity verification.", hiring_signal="confirmed",
                                                  open_reqs=PINDROP), now=NOW, max_roles=9).roles)
    assert order.index("Production Support Engineer (8 am - 5 pm ET)") > order.index("Senior Engineer, Cloud Operations (Contract Position)")
    assert order.index("Production Support Engineer (8 am - 5 pm ET)") < order.index("Director of Demand Generation (EMEA)")


# --- the whole posting list, not only the first ten (found on the OneTrust campaign card) ----------------------------------
# Import caches ``open_reqs`` = the first ten postings and keeps all of them on ``raw_prospect["postings"]``. OneTrust lists 106
# openings, its Atlanta engineering role is the 94th, and ranking only the cached ten could never find it.

def onetrust_like(extra_at=93, total=106):
    postings = [posting(f"Account Executive {i}", "Denver, Colorado", "US", "non_tech_ops", "2026-12-01T00:00:00Z") for i in range(total)]
    postings[extra_at] = posting("Staff Software Engineer - Reporting, Data Platform & Observability", "Atlanta, Georgia", "US",
                                 "software_dev", "2026-09-17T16:58:38Z", "Build the reporting data platform and observability tooling.")
    return postings


def onetrust_prospect(full, cached, **kw):
    return ImportedProspect(research_domain="onetrust.com", name="OneTrust", industry="Privacy software",
                            description="OneTrust enables responsible innovation through connected governance.",
                            hiring_signal="confirmed", open_reqs=cached, raw_prospect={"postings": full}, **kw)


def test_an_engineering_role_beyond_the_first_ten_postings_reaches_the_sheet():
    full = onetrust_like()
    prospect = onetrust_prospect(full, full[:10])
    assert "Staff Software Engineer - Reporting, Data Platform & Observability" not in [p["title"] for p in prospect.open_reqs]
    sheet = context.build(prospect, now=NOW)
    assert titles(sheet.roles)[0] == "Staff Software Engineer - Reporting, Data Platform & Observability"
    assert len(sheet.roles) <= context.MAX_ROLES == 3                            # the limit is unchanged


def test_the_roles_are_the_researched_records_with_nothing_added():
    full = onetrust_like()
    sheet = context.build(onetrust_prospect(full, full[:10]), now=NOW)
    role = sheet.roles[0]
    assert role.location == "Atlanta, Georgia" and "reporting data platform" in role.excerpt.lower()
    assert all(t in {p["title"] for p in full} for t in titles(sheet.roles))
    assert role.id == "R1" and "urgent" not in sheet.support_text().lower()


def test_the_full_list_is_used_only_when_it_extends_the_cached_one():
    full = onetrust_like()
    changed = [dict(p) for p in full]
    changed[0]["title"] = "Something Else"                                        # not the same openings: do not trust it
    assert context.posting_pool(onetrust_prospect(changed, full[:10])) == full[:10]
    assert context.posting_pool(onetrust_prospect(full[:10], full[:10])) == full[:10]       # nothing more to add
    assert context.posting_pool(onetrust_prospect([], full[:10])) == full[:10]              # no full list kept
    assert context.posting_pool(onetrust_prospect("not a list", full[:10])) == full[:10]
    assert context.posting_pool(onetrust_prospect(full, full[:10])) == full
    assert context.posting_pool(ImportedProspect(research_domain="x.io", name="X")) == []   # no postings at all


def test_a_company_with_no_full_list_ranks_its_cached_roles_exactly_as_before():
    cached = onetrust_like()[:10]
    prospect = ImportedProspect(research_domain="onetrust.com", name="OneTrust", industry="Privacy software",
                                description="OneTrust enables responsible innovation.", hiring_signal="confirmed", open_reqs=cached)
    assert titles(context.build(prospect, now=NOW).roles) == [p["title"] for p in cached[:3]]


@pytest.mark.parametrize("title", ["GTM Engineer, Revenue Operations", "Senior GTM Engineer", "Go-to-Market Engineer",
                                   "Revenue Systems Engineer", "Pre-Sales Engineer"])
def test_go_to_market_engineering_titles_are_not_treated_as_technology_hiring(title):
    assert context._relevance({"title": title, "delivery_fit": "US"}) == 2


@pytest.mark.parametrize("title", ["Senior Security Engineer", "Software Engineer II - Database Engineering (PostgreSQL)",
                                   "Staff Application Security Engineer", "Principal Software Security Architect", "Web Developer"])
def test_ordinary_engineering_titles_stay_technical(title):
    assert context._relevance({"title": title, "delivery_fit": "LATAM"}) == 0
