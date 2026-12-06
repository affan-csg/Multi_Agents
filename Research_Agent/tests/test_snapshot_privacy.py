"""Snapshot privacy rules. Every person, address and number here is invented."""

from __future__ import annotations

import copy
import json
from datetime import datetime

import pytest

from csg import snapshots
from csg.models import Company, JobPosting

NOW = datetime(2026, 3, 10)
HUNTER = {"email": "dana.quill@acme.example", "first_name": "Dana", "last_name": "Quill",
          "linkedin_url": "https://www.linkedin.com/in/dana-quill-1", "source": "hunter"}
ABOUT = "https://acme.example/about"


def _leader(name: str, title: str, url: str = ABOUT, **extra) -> dict:
    return {"field": "leadership", "claim": {"name": name, "title": title}, "source_url": url,
            "source_tier": 1, "confidence": "high", "retrieved_at": "2026-03-01T00:00:00+00:00",
            "excerpt": f"{name} serves as {title}.", **extra}


def _assessment(**extra) -> dict:
    base = {"assessment_id": "a1", "domain": "acme.example", "assessment_version": 1,
            "evidence": [], "decision_makers": [], "criteria_assessments": []}
    base.update(extra)
    return base


def _hunter_decision_maker(**extra) -> dict:
    return {"decision_maker_id": "d1", "name": "Dana Quill", "title": "Head of Talent",
            "persona": "talent_hr_leader", "hunter_email": HUNTER["email"],
            "hunter_outcome": "valid", "hunter_checked_at": "2026-03-01T00:00:00+00:00", **extra}


def _build(company: Company, *, assessment=None, contacts=(HUNTER,), postings=()):
    return snapshots.build(company, postings, assessment=assessment, contacts=list(contacts), as_of=NOW)


def _text(built) -> str:
    return json.dumps([built.snapshot, built.postings], ensure_ascii=False)


def test_hunter_people_and_contact_details_are_excluded_everywhere():
    company = Company(domain="acme.example", description=(
        "Ask DANA   QUILL on (415) 555-0134 or +44 20 7946 0958, "
        "profile https://www.linkedin.com/in/dana-quill-1/ or tel:+14155550134."))
    posting = JobPosting(domain="acme.example", external_id="1", title="Engineer",
                         description="Recruiter: Dana Quill <dana.quill@acme.example>",
                         raw={"note": "dana quill"})
    built = _build(company, postings=[posting], assessment=_assessment(
        decision_makers=[_hunter_decision_maker()],
        criteria_assessments=[{"criterion": "decision_maker", "notes": "Dana Quill found"}]))
    text = _text(built).lower()
    for secret in ("dana", "quill", "555-0134", "7946", "4155550134", "linkedin.com/in", "head of talent"):
        assert secret not in text, secret
    assert built.snapshot["assessment"]["decision_makers"] == []
    assert built.report["decision_makers_removed"] == 1
    assert snapshots.contact_leaks([built.snapshot, built.postings], built.privacy) == 0


def test_public_executive_is_kept_with_role_source_and_provenance():
    company = Company(domain="acme.example", research_evidence=[_leader("Ira Vale", "Chief Executive Officer")],
                      research_outcomes={"founders": {
                          "status": "accepted_and_mapped", "source_url": ABOUT, "source_tier": 1,
                          "value": [{"name": "Ira Vale", "title": "Co-founder"}]}})
    built = _build(company, assessment=_assessment(evidence=[
        {**_leader("Ira Vale", "Chief Executive Officer"), "criterion": "company_leadership",
         "evidence_id": "e1"}]))
    kept = built.snapshot["company"]["research_evidence"]
    assert kept == company.research_evidence            # untouched, provenance included
    assert built.snapshot["company"]["research_outcomes"]["founders"]["value"][0]["name"] == "Ira Vale"
    assert built.snapshot["assessment"]["evidence"][0]["claim"]["name"] == "Ira Vale"
    assert built.report["retained_roles"] == [
        {"role": "Chief Executive Officer", "source_url": ABOUT},
        {"role": "Co-founder", "source_url": ABOUT}]
    assert built.report["public_executives_retained"] == 1
    assert ABOUT in built.snapshot["source_urls"]


@pytest.mark.parametrize("entry", [
    _leader("Noa Penn", "Software Engineer"),                          # not useful
    _leader("Noa Penn", ""),                                           # no role
    _leader("Noa Penn", "CTO", url=""),                                # no source
    _leader("Noa Penn", "CTO", url="https://hunter.io/search/acme"),   # Hunter source
    _leader("Noa Penn", "CTO", source_type="hunter"),
    {"field": "leadership", "claim": "Noa Penn runs engineering.", "source_url": ABOUT},
    {"field": "leadership", "claim": {"name": "Noa Penn"}, "source_url": ABOUT},
    {"field": "founders", "claim": {"founders": ["Noa Penn"]}, "source_url": ABOUT,
     "excerpt": "Noa Penn founded it."},
    {"field": "founders", "claim": {"founders": [{"name": "Noa Penn", "title": "Intern"}]},
     "source_url": ABOUT, "excerpt": "Noa Penn interned."},
])
def test_person_records_without_a_useful_sourced_role_are_removed(entry):
    built = _build(Company(domain="acme.example", research_evidence=[entry]), contacts=())
    assert built.snapshot["company"]["research_evidence"] == []
    assert "Noa Penn" not in _text(built)
    assert built.report["person_records_removed"] >= 1


def test_role_less_outcome_entries_and_non_person_evidence():
    company = Company(domain="acme.example", research_outcomes={
        "founders": {"status": "x", "source_url": ABOUT, "value": ["Noa Penn"]}},
        research_evidence=[{"field": "industry", "claim": "Software", "source_url": ABOUT}])
    absent = {"evidence_id": "e9", "criterion": "company_leadership", "claim": {},
              "evidence_status": "unavailable", "unavailable_reason": "none found"}
    built = _build(company, contacts=(), assessment=_assessment(evidence=[absent]))
    assert built.snapshot["company"]["research_outcomes"]["founders"]["value"] == []
    assert len(built.snapshot["company"]["research_evidence"]) == 1
    assert built.snapshot["assessment"]["evidence"] == [absent]


def test_a_contact_who_is_also_a_public_executive_keeps_only_the_public_record():
    company = Company(domain="acme.example", research_evidence=[_leader("Dana Quill", "Chief People Officer")])
    built = _build(company, assessment=_assessment(decision_makers=[_hunter_decision_maker()]))
    assert built.snapshot["company"]["research_evidence"][0]["claim"]["name"] == "Dana Quill"
    assert built.snapshot["assessment"]["decision_makers"] == []
    text = _text(built)
    assert HUNTER["email"] not in text and "dana-quill-1" not in text and "hunter_" not in text


def test_decision_maker_not_from_hunter_needs_evidence_that_names_them():
    evidence = [{"evidence_id": "e1", "claim": {"text": "Lee Moss leads hiring"}, "source_url": ABOUT},
                {"evidence_id": "e2", "claim": {"text": "unrelated"}, "source_url": ABOUT}]
    people = [{"decision_maker_id": "ok", "name": "Lee Moss", "title": "VP Talent", "evidence_ids": ["e1"]},
              {"decision_maker_id": "no", "name": "Kim Ash", "title": "VP Talent", "evidence_ids": ["e2"]},
              {"decision_maker_id": "none", "name": "Sam Reed", "title": "VP Talent"}]
    built = _build(Company(domain="acme.example"), contacts=(),
                   assessment=_assessment(evidence=evidence, decision_makers=people))
    kept = built.snapshot["assessment"]["decision_makers"]
    assert [p["decision_maker_id"] for p in kept] == ["ok"]
    assert kept[0]["source_urls"] == [ABOUT]


def test_profile_links_are_removed_from_text_but_kept_as_public_provenance():
    url = "https://www.linkedin.com/in/ira-vale"
    entry = _leader("Ira Vale", "CEO", url=url, excerpt=f"See {url} for Ira.")
    built = _build(Company(domain="acme.example", research_evidence=[entry]), contacts=())
    kept = built.snapshot["company"]["research_evidence"][0]
    assert kept["source_url"] == url and kept["excerpt"] == "See [profile link removed] for Ira."


def test_ordinary_numbers_are_not_mistaken_for_phone_numbers():
    text = ("Raised $1,200,000,000 in 2024-2025. Salary 120,000 - 150,000. Req 4155550134. "
            "https://acme.example/jobs/415-555-0134 build 10.12.2024")
    assert snapshots.scrub(text) == text


def test_inputs_are_not_modified():
    company = Company(domain="acme.example", research_evidence=[_leader("Noa Penn", "Intern")])
    assessment = _assessment(decision_makers=[_hunter_decision_maker()])
    contacts = [dict(HUNTER)]
    before = copy.deepcopy((company.model_dump(), assessment, contacts))
    _build(company, assessment=assessment, contacts=contacts)
    assert (company.model_dump(), assessment, contacts) == before


def test_contact_changes_alone_do_not_make_a_new_state():
    company = Company(domain="acme.example", description="A company.")
    assert (_build(company, contacts=()).snapshot["content_sha256"]
            == _build(company).snapshot["content_sha256"])


def test_build_refuses_if_contact_data_would_remain(monkeypatch):
    monkeypatch.setattr(snapshots, "scrub", lambda value, privacy=None: value)
    with pytest.raises(ValueError, match="contact data"):
        _build(Company(domain="acme.example", description="Mail Dana Quill"))


def test_nothing_is_captured_when_contact_records_cannot_be_read():
    class Conn:
        def select(self, table, **_):
            if table == "contacts":
                raise RuntimeError("unavailable")
            return []

        def rpc(self, *_):
            raise AssertionError("captured without knowing what to exclude")

    with pytest.raises(snapshots.LineageError):
        snapshots.capture(Conn(), Company(domain="acme.example"), [], reason="research")
