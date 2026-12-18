"""Audit finding E -- the banned-claim patterns catch what CSG may not claim about ITSELF, and nothing else.

"The role has been open for 2 years" (a span of time about a company's role) and "placement-free" (a compound word that
says nothing about CSG's results) used to be reported as banned claims. They are not. Every case that must still be an
error is pinned beside them: the fix narrows the patterns, it does not weaken what they find. A span of time is also
still checked against the research: a role that has been open 108 days is not "open for 2 years".
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from outreach import context, draft_quality as dq, positioning
from outreach.config import load_config
from outreach.models import ImportedProspect

CFG = load_config()
GUIDE = positioning.load()
NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
MIDDLE = (
    "Northwind has a Senior Platform Engineer role open in Austin, and it centres on running Kubernetes on AWS. "
    "Platform hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about "
    "that role, or is someone else closer to it?")


def banned(text):
    return {r.id for r, _ in GUIDE.never_claimed(text)}


# --- the patterns ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Open for 2 years",
    "The Senior Platform Engineer role has been open for 2 years.",
    "That req has sat open for over 2 years, so a fresh search may help.",
    "We noticed the role has been open for 2 years.",
    "The role has been open for 2 years, so we thought it worth a note.",
    "The search has run 3 years without a hire.",
])
def test_a_span_of_time_about_a_role_is_not_a_years_in_business_claim(text):
    assert "years_in_business" not in banned(text)


@pytest.mark.parametrize("text", [
    "We have 15 years of experience.",
    "CSG has been recruiting for over 10 years.",
    "We've been in business for 12 years.",
    "With over 20 years in staffing, we know this market.",
    "20+ years of recruiting.",
    "Over the last 12 years, we've helped dozens of firms.",
    "12 years in business",
    "Decades of experience in tech hiring.",
    "Our firm has 8 years placing engineers.",
])
def test_years_csg_claims_for_itself_are_still_banned(text):
    assert "years_in_business" in banned(text)


@pytest.mark.parametrize("text", [
    "A placement-free model.",
    "Placement-free hiring support.",
    "No pre-placement paperwork.",
])
def test_placement_inside_a_compound_word_is_not_a_placement_claim(text):
    assert "placement_counts" not in banned(text)


@pytest.mark.parametrize("text", [
    "We placed 40 engineers last year.",
    "We've placed engineers at similar firms.",
    "200 placements and counting.",
    "Our placement record speaks for itself.",
    "A strong placement rate.",
    "Candidates placed within weeks.",
    "Successful placements across the US.",
])
def test_placement_claims_are_still_banned(text):
    assert "placement_counts" in banned(text)


# --- through the quality check ---------------------------------------------------------------------------------

def _prospect(posted_at):
    return ImportedProspect(
        research_domain="northwind.io", name="Northwind", industry="Logistics software",
        description="Northwind builds route-optimization software for freight carriers.",
        contact_name="Dana Lee", contact_email="dana@northwind.io", contact_position="Head of Talent Acquisition",
        hiring_signal="confirmed",
        open_reqs=[{"title": "Senior Platform Engineer", "location": "Austin, TX", "url_kind": "job",
                    "posted_at": posted_at, "description": "You will run our Kubernetes clusters on AWS."}])


def _check(sentence, posted_at):
    p = _prospect(posted_at)
    body = f"Hi Dana,\n\n{MIDDLE} {sentence}\n\nBest,\n{SIG}"
    return dq.evaluate(CFG, p, "Platform hiring at Northwind", body, sheet=context.build(p, now=NOW), guide=GUIDE)


def _codes(report):
    return {i.code for i in report.issues}


def test_a_role_open_for_two_years_may_say_so():
    report = _check("That role has been open for 2 years.", "2024-12-18T00:00:00Z")
    assert not _codes(report) & {"banned_claim", "unsupported_number"}, report.codes()
    report = _check("It has been open about 24 months.", "2024-12-18T00:00:00Z")
    assert not _codes(report) & {"banned_claim", "unsupported_number"}, report.codes()


def test_the_span_must_still_match_how_long_the_role_has_been_open():
    # open 108 days -- not 2 years, not 5 years (a single digit used to slip through as "a digit that counts nothing")
    for sentence, detail in (("That role has been open for 2 years.", "2 years"),
                             ("It has been listed for 5 years.", "5 years")):
        report = _check(sentence, "2026-09-01T00:00:00Z")
        hits = [i for i in report.issues if i.code == "unsupported_number"]
        assert hits and hits[0].detail == detail and hits[0].severity == dq.ERROR
        assert "banned_claim" not in _codes(report)
    assert "unsupported_number" not in _codes(_check("That role has been open about 108 days.", "2026-09-01T00:00:00Z"))


def test_placement_free_is_not_reported_as_a_banned_claim():
    report = _check("Our approach is placement-free.", "2026-09-01T00:00:00Z")
    assert "banned_claim" not in _codes(report), [i.detail for i in report.issues]


def test_a_real_years_in_business_or_placement_claim_is_still_an_error_in_a_draft():
    for sentence in ("We have 15 years of experience in this market.", "We placed 40 engineers last year."):
        report = _check(sentence, "2026-09-01T00:00:00Z")
        assert "banned_claim" in _codes(report) and report.needs_repair(), report.codes()
