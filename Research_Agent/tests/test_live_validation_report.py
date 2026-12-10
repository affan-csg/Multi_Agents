"""The live-validation report must never count an unverified value as grounded.

``scripts/live_validation_final_test.py`` is a standalone script (never imported by
product code), so it is loaded the way ``test_benchmark_harness`` loads its script.
Only ``measure`` is exercised: no network, database or provider is touched.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from csg.models import Company

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


@pytest.fixture(scope="module")
def lv():
    spec = importlib.util.spec_from_file_location("live_validation_final_test_under_test",
                                                  _SCRIPTS / "live_validation_final_test.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _company() -> Company:
    outcomes = {
        # Accepted on the model's word with a source URL: not verified.
        "headquarters": {"status": "accepted", "value": "Austin, TX", "verification": "model_reported",
                         "confidence": "low",
                         "model_reported": {"source_url": "https://example.com/about",
                                            "grounding_reason_code": "url_not_in_grounding"}},
        # Genuinely grounded by the provider's grounding metadata.
        "revenue": {"status": "accepted_and_mapped", "value": 1000000, "verification": "grounded",
                    "confidence": "high"},
        # Confirmed on the page the claim cites.
        "employee_range": {"status": "accepted", "value": "201-500", "verification": "page_verified",
                           "page_verified": {"url": "https://example.com/careers", "own_site": True}},
        # Read from the company's own site.
        "funding": {"status": "accepted", "value": "Series B", "verification": "official_site_fetch"},
        # Found but refused by a judgement rule: a candidate, not accepted.
        "industry": {"status": "found_but_rejected",
                     "candidate": {"value": "Security", "reason_code": "validation_failed",
                                   "source_url": "https://example.com/x"}},
        # Searched and absent.
        "description": {"status": "searched_but_not_found"},
    }
    evidence = [
        {"field": "headquarters", "claim": "Austin, TX", "source_url": "https://example.com/about",
         "excerpt": "Our headquarters are in Austin, Texas.", "confidence": "low", "model_reported": True},
        {"field": "employee_range", "claim": "201-500", "verification_path": "page_verified",
         "excerpt": "We are a team of about 350.", "page_check": {"result": "supported"}},
        {"field": "revenue", "claim": 1000000, "source_url": "https://example.com/news",
         "excerpt": "Revenue reached $1M."},
    ]
    return Company(domain="example.com", name="Example", research_outcomes=outcomes, research_evidence=evidence)


def _measure(lv, company):
    return lv.measure(company, seconds=1.0, reason=None, requests=[])


def test_a_model_reported_field_has_its_own_class_and_is_never_grounded(lv):
    result = _measure(lv, _company())
    assert result["accepted_path_by_field"]["headquarters"] == "model_reported"
    assert result["accepted_by_path"]["model_reported"] == 1
    assert result["accepted_by_path"]["grounded"] == 1          # revenue only
    assert result["accepted_path_by_field"]["revenue"] == "grounded"


def test_a_model_reported_field_keeps_its_url_and_excerpt_and_says_it_is_not_verified(lv):
    company = _company()
    before = json.dumps(company.research_evidence, sort_keys=True, default=str)
    result = _measure(lv, company)
    [entry] = result["model_reported"]["fields"]
    assert entry["field"] == "headquarters"
    assert entry["source_url"] == "https://example.com/about"
    assert entry["excerpt"] == "Our headquarters are in Austin, Texas."
    assert entry["value"] == '"Austin, TX"'
    assert entry["confidence"] == "low"
    assert entry["grounding_reason_code"] == "url_not_in_grounding"
    assert entry["label"] == result["model_reported"]["label"] == "reported by the model — not verified"
    assert result["model_reported"]["count"] == 1
    assert json.dumps(company.research_evidence, sort_keys=True, default=str) == before   # evidence untouched


def test_a_model_reported_field_is_never_listed_as_page_verified(lv):
    result = _measure(lv, _company())
    assert [item["field"] for item in result["page_verified_audit"]] == ["employee_range"]
    assert result["accepted_path_by_field"]["employee_range"] == "page_verified"
    assert result["accepted_path_by_field"]["funding"] == "own_site"


def test_missing_and_unsupported_fields_are_not_counted_as_accepted(lv):
    result = _measure(lv, _company())
    assert result["statuses"]["industry"] == "candidate"
    assert result["statuses"]["description"] == "searched_but_not_found"
    assert result["statuses"]["services"] == "absent"
    for field in ("industry", "description", "services"):
        assert field not in result["accepted_path_by_field"]
    assert [c["field"] for c in result["candidates"]] == ["industry"]


def test_the_classes_are_mutually_exclusive_and_add_up(lv):
    result = _measure(lv, _company())
    by_path = result["accepted_by_path"]
    assert set(by_path) == set(lv.PATHS)
    assert by_path == {"page_verified": 1, "own_site": 1, "grounded": 1, "model_reported": 1}
    assert sum(by_path.values()) == result["accepted"] == len(result["accepted_path_by_field"]) == 4
    # every accepted field is in exactly one class
    assert sorted(result["accepted_path_by_field"].values()) == sorted(
        name for name, count in by_path.items() for _ in range(count))
    # every tracked field has exactly one status
    assert sum(result["counts"].values()) == len(result["statuses"])
    json.dumps(result, default=str)


def test_a_company_with_no_model_reported_values_reports_zero(lv):
    company = _company()
    del company.research_outcomes["headquarters"]
    result = _measure(lv, company)
    assert result["accepted_by_path"]["model_reported"] == 0
    assert result["model_reported"] == {"label": lv.MODEL_REPORTED_LABEL, "count": 0, "fields": []}
