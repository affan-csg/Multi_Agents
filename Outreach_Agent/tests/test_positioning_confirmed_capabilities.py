"""The five capabilities the business owner confirmed on 2026-12-18 -- direct hire, contract staffing, contract-to-hire,
US onshore sourcing and LATAM nearshore sourcing -- and the guarantee that nothing else was switched on with them.

Offline and deterministic: the guide is a YAML file and ``draft_quality.evaluate`` never calls a model.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from outreach import config, context, draft_quality as dq, drafting, positioning
from outreach.config import load_config
from outreach.models import ImportedProspect

PACKAGED = Path(config.PROJECT_ROOT) / "config" / "csg_positioning.yaml"
CFG = load_config()
NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"

CONFIRMED = {
    "model_direct_hire": "engagement_model",
    "model_contract": "engagement_model",
    "model_contract_to_hire": "engagement_model",
    "delivery_us_onshore": "delivery",
    "delivery_latam_nearshore": "delivery",
}
# Everything else in the guide stays exactly as it was: waiting for a person to confirm it.
STILL_UNCONFIRMED = (
    "practice_ai_ml", "practice_mlops", "practice_data_engineering", "practice_devops", "practice_platform_devsecops",
    "practice_cloud", "practice_software", "practice_product_qa", "practice_security_grc", "delivery_pakistan_offshore",
    "legacy_embedded_team", "legacy_recruiting_as_a_service", "legacy_executive_search",
)


def guide() -> positioning.Positioning:
    return positioning.load(PACKAGED)


def guide_before_confirmation() -> positioning.Positioning:
    """The packaged guide with the five capabilities switched back to ``needs_confirmation``: what the file said before."""
    data = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    for claim in data["claims"]:
        if claim["id"] in CONFIRMED:
            claim["status"] = "needs_confirmation"
    return positioning.parse(data)


def prospect(**kw) -> ImportedProspect:
    """A company shaped like the Fullstory record: a Bogota backend role, US roles, a general recruiting mailbox."""
    postings = [
        {"title": "Staff Software Engineer, Backend", "location": "Bogotá, Colombia", "employment_type": "FullTime",
         "url_kind": "job", "practice_area": "software_dev", "delivery_fit": "LATAM", "posted_at": "2026-11-02T14:58:11Z",
         "description": "As our Staff Software Engineer on the Guides & Surveys team you will help our customers guide, "
                        "survey and engage their users in real time. You will own the back-end service that stores guides."},
        {"title": "Data Engineer", "location": "Atlanta", "employment_type": "FullTime", "url_kind": "job",
         "practice_area": "data_engineering", "delivery_fit": "US", "posted_at": "2026-12-01T20:10:58Z",
         "description": "Build and operate data pipelines that pull data from third-party systems into BigQuery."},
    ]
    base = dict(research_domain="fullstory.com", name="Fullstory", industry="Enterprise Software", region="GA",
                description="Fullstory automatically captures every user interaction.",
                contact_name="Fullstory Talent Acquisition Team", contact_email="talent@fullstory.com",
                contact_position="Talent Acquisition / Recruiting Team", hiring_signal="confirmed", open_reqs=postings)
    base.update(kw)
    return ImportedProspect(**base)


def email(middle: str, greeting: str = "Hello Fullstory Talent Acquisition Team,") -> str:
    return f"{greeting}\n\n{middle}\n\nBest regards,\n\n{SIG}"


INTRO = ("I noticed Fullstory is hiring a Staff Software Engineer, Backend in Bogotá, Colombia, on the Guides & Surveys "
         "team. CSG (Career Source Group) is a US talent delivery firm specialised in technology and AI hiring.")
ASK = "Could you connect me with the recruiter responsible for engineering hiring or external staffing partnerships?"


def check(middle: str, guide_: positioning.Positioning | None = None, **kw) -> dq.QualityReport:
    p = prospect()
    return dq.evaluate(CFG, p, "Supporting Fullstory's Engineering Hiring", email(middle), sheet=context.build(p, now=NOW, max_roles=5),
                       guide=guide_ or guide(), **kw)


def codes(report: dq.QualityReport) -> set[str]:
    return {i.code for i in report.issues}


# --- the five claims --------------------------------------------------------------------------------------------

def test_exactly_the_identity_and_the_five_capabilities_are_confirmed():
    g = guide()
    assert sorted(c.id for c in g.confirmed()) == sorted(["csg_identity", *CONFIRMED])
    for cid, kind in CONFIRMED.items():
        claim = g.by_id(cid)
        assert claim.kind == kind and claim.confirmed, cid
        assert "business owner" in claim.source and "2026-12-18" in claim.source, cid     # the source says who confirmed it


def test_nothing_else_was_switched_on_with_them():
    g = guide()
    for cid in STILL_UNCONFIRMED:
        assert g.by_id(cid) is not None and g.by_id(cid).status == "needs_confirmation", cid
    # every claim in the file is one of the three groups: nothing was added or dropped
    assert {c.id for c in g.claims} == {"csg_identity", *CONFIRMED, *STILL_UNCONFIRMED}
    assert not [c for c in g.claims if c.kind == "proof_point"]                           # still no client, result or number


def test_the_banned_claim_rules_are_unchanged():
    ids = [r.id for r in guide().never]
    assert ids == ["guarantee", "past_results", "placement_counts", "client_names", "years_in_business", "speed_claim",
                   "vetting_claim", "cost_claim"]


def test_the_wording_says_sourcing_and_recruitment_not_results():
    texts = {cid: guide().by_id(cid).text for cid in CONFIRMED}
    assert texts["delivery_us_onshore"] == "CSG sources onshore talent in the US"
    assert texts["delivery_latam_nearshore"] == "CSG sources nearshore talent in Latin America (LATAM)"
    assert "contract staffing" in texts["model_contract"]
    assert "contract-to-hire" in texts["model_contract_to_hire"]
    assert "direct-hire" in texts["model_direct_hire"]


# --- they pass validation ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("sentence", [
    "We can work on a direct-hire, contract or contract-to-hire basis.",
    "We handle direct hire as well as contract staffing.",
    "Contract-to-hire is an option if you want to see the work first.",
    "Our LATAM nearshore sourcing could be a natural fit for the Bogotá role.",
    "We source nearshore talent in Latin America.",
    "Our US onshore sourcing could support the roles you hire for in the US.",
    "CSG sources onshore talent in the US and nearshore talent in LATAM.",
])
def test_confirmed_capabilities_are_not_reported_as_unconfirmed(sentence):
    assert guide().mentioned_unconfirmed(sentence) == []
    report = check(f"{INTRO}\n\n{sentence}\n\n{ASK}")
    assert "unconfirmed_service" not in codes(report), report.codes()
    assert "banned_claim" not in codes(report), report.codes()
    assert not report.errors, [i.as_dict() for i in report.errors]


def test_the_fullstory_draft_had_four_false_positive_errors_and_has_none_now():
    body_middle = (
        "I noticed Fullstory is recruiting for technical roles, including a Staff Software Engineer, Backend position in "
        "Bogotá, Colombia.\n\nAt Career Source Group, we support technology companies through direct-hire, contract, and "
        "contract-to-hire solutions. Our US onshore and LATAM nearshore talent network could provide additional sourcing "
        f"support across these hiring needs.\n\n{ASK}")
    old_guide = guide_before_confirmation()
    before = check(body_middle, old_guide)
    assert sorted(i.detail for i in before.issues if i.code == "unconfirmed_service") == sorted(
        old_guide.by_id(cid).text for cid in
        ("model_contract_to_hire", "model_direct_hire", "delivery_us_onshore", "delivery_latam_nearshore"))
    assert len(before.errors) == 4
    after = check(body_middle)
    assert "unconfirmed_service" not in codes(after) and not after.errors, [i.as_dict() for i in after.errors]


# --- unrelated unsupported claims still fail -------------------------------------------------------------------------

@pytest.mark.parametrize("sentence, claim_id", [
    ("We also place engineers from our Pakistan offshore team.", "delivery_pakistan_offshore"),
    ("Our offshore pool can cover the rest.", "delivery_pakistan_offshore"),
    ("We run executive search for CTOs.", "legacy_executive_search"),
    ("We offer recruiting-as-a-service.", "legacy_recruiting_as_a_service"),
    ("We also provide recruitment process outsourcing.", "legacy_recruiting_as_a_service"),
    ("We can embed an embedded team with you.", "legacy_embedded_team"),
    ("We recruit for machine learning roles.", "practice_ai_ml"),
    ("Our MLOps recruiters can help.", "practice_mlops"),
    ("We specialise in cybersecurity and GRC hiring.", "practice_security_grc"),
    ("We recruit for DevSecOps and platform engineering.", "practice_platform_devsecops"),
    ("We cover cloud engineering searches.", "practice_cloud"),
    ("We hire business analyst and quality assurance talent.", "practice_product_qa"),
])
def test_unrelated_unconfirmed_services_still_fail(sentence, claim_id):
    assert claim_id in {c.id for c in guide().mentioned_unconfirmed(sentence)}
    report = check(f"{INTRO}\n\n{sentence}\n\n{ASK}")
    assert "unconfirmed_service" in codes(report)
    assert any(i.severity == dq.ERROR for i in report.issues if i.code == "unconfirmed_service")


@pytest.mark.parametrize("sentence, rule", [
    ("Our pre-vetted LATAM nearshore engineers are ready.", "vetting_claim"),
    ("We guarantee direct-hire results.", "guarantee"),
    ("We've placed contract-to-hire engineers in Colombia.", "past_results"),
    ("Our contract staffing fills roles in 10 days.", "speed_claim"),
    ("With over 20 years in direct-hire recruiting we know this market.", "years_in_business"),
    ("Our US onshore sourcing can save you 30% on agency fees.", "cost_claim"),
    ("We are trusted by leading SaaS brands.", "client_names"),
])
def test_confirming_a_capability_does_not_open_the_banned_claims(sentence, rule):
    assert rule in {r.id for r, _ in guide().never_claimed(sentence)}
    report = check(f"{INTRO}\n\n{sentence}\n\n{ASK}")
    assert "banned_claim" in codes(report) and report.errors


def test_a_confirmed_capability_does_not_license_an_invented_number_or_technology():
    report = check(f"{INTRO}\n\nOur LATAM nearshore sourcing covers 40 Rust engineers.\n\n{ASK}")
    assert {"unsupported_number", "unsupported_technology"} <= codes(report)


def test_unsupported_hiring_claims_about_the_company_still_fail():
    report = check(f"{INTRO}\n\nYou are not currently hiring engineers in the US, but our US onshore sourcing is ready.\n\n{ASK}")
    assert "unsupported_hiring_claim" in codes(report)


def test_citing_an_unconfirmed_claim_id_is_still_an_error():
    report = check(f"{INTRO}\n\nOur LATAM nearshore sourcing could help.\n\n{ASK}",
                   csg_claims=["delivery_latam_nearshore", "delivery_pakistan_offshore", "practice_devops"])
    assert "unconfirmed_claim_id" in codes(report)
    detail = next(i.detail for i in report.issues if i.code == "unconfirmed_claim_id")
    assert "delivery_pakistan_offshore" in detail and "practice_devops" in detail and "delivery_latam_nearshore" not in detail
    assert "unconfirmed_claim_id" not in codes(check(f"{INTRO}\n\n{ASK}", csg_claims=list(CONFIRMED) + ["csg_identity"]))


# --- the drafting and revision prompts see all five ----------------------------------------------------------------

def test_the_drafting_prompt_lists_all_five_capabilities_and_nothing_unconfirmed():
    g = guide()
    sheet = context.build(prospect(), now=NOW)
    block = drafting._csg_block(g, g.select_angle(sheet))
    for cid in ("csg_identity", *CONFIRMED):
        assert f"{cid}: " in block, cid
    for unconfirmed in STILL_UNCONFIRMED:
        assert f"{unconfirmed}:" not in block, unconfirmed
    assert "pakistan" not in block.lower() and "offshore" not in block.lower()
    assert "Nothing else about CSG may be stated" in block


def test_the_revision_prompt_lists_all_five_capabilities_and_nothing_unconfirmed():
    g = guide()
    sheet = context.build(prospect(), now=NOW)
    prompt = drafting._revise_prompt(CFG, sheet, g, "Subject", "Hello,\n\nBody", "make it shorter", [], SIG, None)
    section = prompt.split("# WHAT YOU MAY SAY ABOUT CSG")[1].split("# CURRENT EMAIL")[0]
    for cid in ("csg_identity", *CONFIRMED):
        assert f"{cid}: " in section, cid
    assert "pakistan" not in section.lower() and "executive search" not in section.lower()


def test_the_angle_leads_with_the_matching_pool_but_lets_the_other_confirmed_claims_be_named():
    g = guide()
    sheet = context.build(prospect(), now=NOW)
    angle = g.select_angle(sheet)
    assert "delivery_latam_nearshore" in angle.ids and "delivery_us_onshore" in angle.ids      # LATAM and US roles
    assert "delivery_pakistan_offshore" not in angle.ids
    line = drafting._angle_line(angle)
    assert "Lead with these" in line and "other confirmed claims" in line and "nothing outside that list" in line
    assert "Offer only these" not in line


@pytest.mark.parametrize("fit, expected", [
    ("US", "delivery_us_onshore"), ("us", "delivery_us_onshore"),
    ("LATAM", "delivery_latam_nearshore"), ("latam_nearshore", "delivery_latam_nearshore"),
])
def test_a_roles_delivery_fit_selects_the_matching_confirmed_pool(fit, expected):
    sheet = SimpleNamespace(roles=[SimpleNamespace(title="Engineer", practice_area=None, delivery_fit=fit)])
    assert expected in guide().select_angle(sheet).ids


def test_pakistan_delivery_is_never_selected_even_when_a_role_matches_it():
    sheet = SimpleNamespace(roles=[SimpleNamespace(title="Engineer", practice_area=None, delivery_fit="Pakistan")])
    assert "delivery_pakistan_offshore" not in guide().select_angle(sheet).ids
    assert guide().select_angle(sheet).ids == ("csg_identity",)
