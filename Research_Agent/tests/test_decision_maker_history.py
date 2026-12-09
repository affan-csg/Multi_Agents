"""The named decision-maker is not a Company Research requirement, and nothing already stored is lost.

Retiring the criterion changed what Company Research asks for and requires. It did not
delete, rewrite or hide a stored value: an assessment written before the retirement keeps
its ``decision_maker`` criterion row in the store, loads, and is handled the same way
for every company whatever its tier or hand-off state. The people Hunter found and their
evidence are the downstream contact data and stay as they were. Invented data; no network.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from csg import contacts, db, evidence_strength, scoring
from csg.research_assessment import REQUIRED_CRITERIA, RETIRED_CRITERIA, derive_readiness
from csg.research_assessment_generation import generate_company_assessment

from test_research_assessment_generation import FakeConn, _company_row

RETIRED_ROW = {"criterion": "decision_maker", "result": "unknown", "evidence_ids": [], "notes": None}
# the three companies of the reported run: the first was Tier B, the others Tier D
DOMAINS = ["logicgate.test", "ocient.test", "tempus.test"]


@pytest.fixture
def store():
    """Three companies, each with an assessment as the older build stored it: the
    retired criterion row is part of the stored row."""
    conn = FakeConn()
    for domain in DOMAINS:
        conn.upsert("companies", [_company_row(domain)], on_conflict="domain")
        generate_company_assessment(conn, domain)
    for row in conn.tables["company_research_assessments"]:
        row["criteria_assessments"] = [*row["criteria_assessments"], dict(RETIRED_ROW)]
    return conn


def _stored(conn, domain):
    return next(r for r in conn.tables["company_research_assessments"] if r["domain"] == domain)


def test_decision_maker_is_not_a_required_criterion_or_a_researched_field():
    assert "decision_maker" not in REQUIRED_CRITERIA
    assert "decision_maker" in RETIRED_CRITERIA
    assert "decision_maker" not in evidence_strength.CORE_FIELDS
    assert "decision_maker" not in open(scoring.__file__, encoding="utf-8").read()


def test_every_company_with_a_stored_retired_row_is_handled_identically(store):
    """Tier B or Tier D, advanced or not: the same stored shape gives the same result."""
    seen = []
    for domain in DOMAINS:
        loaded = db.latest_research_assessment(store, domain)
        assert loaded is not None, domain            # a historical record stays readable
        seen.append(([c.criterion for c in loaded.criteria_assessments],
                     loaded.readiness_status, len(loaded.decision_makers)))
    assert seen[0] == seen[1] == seen[2]
    assert "decision_maker" not in seen[0][0]
    assert set(seen[0][0]) == set(REQUIRED_CRITERIA)


def test_reading_an_assessment_never_rewrites_or_deletes_what_is_stored(store):
    before = copy.deepcopy(store.tables["company_research_assessments"])
    for domain in DOMAINS:
        db.latest_research_assessment(store, domain)
        generate_company_assessment(store, domain)        # nothing changed: no new version either
    after = store.tables["company_research_assessments"]
    assert after == before
    assert all(RETIRED_ROW in row["criteria_assessments"] for row in after)


def test_a_later_assessment_is_a_new_version_and_the_old_one_keeps_its_stored_row(store, monkeypatch):
    """A Hunter contact arrives for the Tier B company: its assessment gains a version with the
    person; version 1, with the retired row it was stored with, is untouched."""
    domain = DOMAINS[0]
    v1 = copy.deepcopy(_stored(store, domain))

    async def find_contacts(_domain, limit=contacts.DEFAULT_LIMIT):
        return [{"email": "jordan@logicgate.test", "first_name": "Jordan", "last_name": "Example",
                 "position": "Chief Technology Officer", "verification": "valid"}]

    monkeypatch.setattr(contacts, "find_contacts", find_contacts)
    asyncio.run(contacts.discover_run(store, [domain]))

    rows = sorted((r for r in store.tables["company_research_assessments"] if r["domain"] == domain),
                  key=lambda r: r["assessment_version"])
    assert [r["assessment_version"] for r in rows] == [1, 2]
    assert rows[0] == v1                                             # history not rewritten
    assert RETIRED_ROW in rows[0]["criteria_assessments"]
    assert "decision_maker" not in {c["criterion"] for c in rows[1]["criteria_assessments"]}
    latest = db.latest_research_assessment(store, domain)
    assert latest.assessment_version == 2
    assert [p.hunter_email for p in latest.decision_makers] == ["jordan@logicgate.test"]
    assert db.get_research_assessment(store, v1["assessment_id"]) is not None   # v1 still readable
    # the other two companies are untouched by it
    for other in DOMAINS[1:]:
        assert [r["assessment_version"] for r in store.tables["company_research_assessments"]
                if r["domain"] == other] == [1]


def test_hunter_contact_data_keeps_its_structure():
    parsed = contacts._parse_emails({"data": {"emails": [{
        "value": "pat@x.test", "first_name": "Pat", "last_name": "Lee", "position": "VP People",
        "seniority": "executive", "department": "hr", "linkedin": "https://linkedin.test/pat",
        "confidence": 91, "verification": {"status": "valid"}}]}})
    assert parsed == [{"email": "pat@x.test", "first_name": "Pat", "last_name": "Lee",
                       "position": "VP People", "seniority": "executive", "department": "hr",
                       "linkedin_url": "https://linkedin.test/pat", "confidence": 91,
                       "verification": "valid"}]


def test_a_missing_decision_maker_never_blocks_readiness():
    """Everything else met, no person named at all: not held back for the missing person."""
    import test_research_assessment as t

    payload = t._readiness_payload()
    payload.decision_makers = []
    assert derive_readiness(payload) == "contact_enrichment_pending"
