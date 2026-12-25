"""Phase B correctness regressions: none-vs-unknown adjacent fixes.

Two bounded correctness fixes from the 2026-12-24 audit:

1. ``website_tags_as_tech_stack``: a technology_stack claim made entirely of
   marketing-site instrumentation (tag managers, CMS, analytics, CDN) is not a
   real engineering stack. Recovery now drops those tags, and an all-tags list
   is recorded as not-found rather than accepted as the stack.
2. ``empty_ats_board_accepted`` over-firing: a company confirmed hiring from a
   non-ATS source (its careers page or a grounded search) may also carry a
   detected ATS provider that listed nothing. That empty board is irrelevant to
   the signal and must not be flagged as a quality problem.
"""

from __future__ import annotations

from datetime import datetime, timezone

from csg import claim_quality
from csg.evidence_strength import _WEBSITE_TAGS


# --- Fix 1: technology_stack website-tag filtering ------------------------


def test_website_tags_are_recognized():
    for tag in ["Google Tag Manager", "WordPress", "HubSpot", "Cloudflare", "jQuery"]:
        assert claim_quality.is_website_tag(tag), tag


def test_real_stack_entries_are_not_website_tags():
    for real in ["Kubernetes", "PostgreSQL", "Go", "Kafka", "Terraform", "React Native"]:
        assert not claim_quality.is_website_tag(real), real


def test_all_tags_list_filters_to_empty():
    assert claim_quality.technology_stack_items(["WordPress", "HubSpot", "Google Analytics"]) == []


def test_mixed_list_keeps_only_real_stack():
    kept = claim_quality.technology_stack_items(["Kubernetes", "WordPress", "Kafka", "Segment"])
    assert kept == ["Kubernetes", "Kafka"]


def test_usable_items_routes_technology_stack():
    assert claim_quality.usable_items("technology_stack", ["WordPress", "Go"]) == ["Go"]
    # other fields are unaffected by the tech-stack rule
    assert claim_quality.usable_items("services", ["Staffing"]) == ["Staffing"]


def test_website_tags_single_source_of_truth():
    # evidence_strength (which the quality report reads) re-exports the same set.
    assert _WEBSITE_TAGS is claim_quality.WEBSITE_TAGS


# --- Fix 2: empty_ats_board_accepted no longer over-fires -----------------

from csg.config import load_config
from csg.research_quality import CompanyInputs, _hiring


def _company(**over):
    base = {
        "domain": "example.com",
        "name": "Example",
        "research_outcomes": {},
        "hiring_signal": "confirmed",
        "ats_provider": "greenhouse",
        "ats_token": "example",
        "ats_detected_by": "token_probe",
        "job_discovery_method": "careers_page",
        "status": "scored",
    }
    base.update(over)
    return base


def _codes(company, postings):
    cfg = load_config()
    inputs = CompanyInputs(company=company, postings=postings, postings_scope="run")
    _hiring_data, issues = _hiring(cfg, inputs, datetime.now(timezone.utc))
    return {i["code"] for i in issues}


def test_empty_board_not_flagged_when_confirmed_via_careers_page():
    # Confirmed from the careers page; the detected greenhouse board listed
    # nothing. The empty board is irrelevant -> no empty_ats_board_accepted.
    company = _company(hiring_signal="confirmed", job_discovery_method="careers_page")
    assert "empty_ats_board_accepted" not in _codes(company, [])


def test_empty_board_still_flagged_when_signal_is_none():
    # A board recorded, nothing from it, signal 'none' -> the board was the
    # basis of a confirmed-none, which is exactly what the flag is for.
    company = _company(hiring_signal="none", job_discovery_method="ats")
    assert "empty_ats_board_accepted" in _codes(company, [])


def test_empty_board_still_flagged_when_method_is_ats():
    company = _company(hiring_signal="confirmed", job_discovery_method="ats")
    assert "empty_ats_board_accepted" in _codes(company, [])
