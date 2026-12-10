"""Everything research records survives being saved, reloaded and resumed. All offline."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_db_roundtrip import FakeConn  # noqa: E402

from csg import consistency, coverage, db, dossier, recency  # noqa: E402
from csg.discovery import research  # noqa: E402
from csg.models import Company  # noqa: E402

LONG = "https://www.example-wire.com/releases/" + "a-long-headline-" * 30


def leader(name, title, **extra):
    return {"field": "leadership", "criterion": "company_leadership", "claim": {"name": name, "title": title},
            "source_url": LONG, "excerpt": f"{name} is {title}.", "evidence_key": name, **extra}


def researched() -> Company:
    start = (date.today() + timedelta(days=60)).isoformat()
    company = Company(domain="orchardlogistics.example", name="Orchard Logistics")
    company.research_evidence = [
        leader("Ada Mensah", "Chief Executive Officer"),
        leader("Ben Koh", "Chief Financial Officer", starts=start, corroborated_by=[LONG]),
    ]
    company.research_outcomes = {
        "leadership": {"status": "accepted_and_mapped", "unconfirmed_people": [leader("Cy Duarte", "CTO")],
                       "superseded_people": [leader("Di Rahman", "CEO")], "confirmed_people": ["Ben Koh"]},
        "customers": {"status": "accepted_and_mapped", "value": ["Oak Foods"], "source_date": "2019-04-02"},
        recency.CHANGES_KEY: {"items": [{"type": "rename", "statement": "Orchard Logistics renamed.",
                                         "source_url": LONG, "date": "2026-02", "new_name": "Orchard"}]},
        coverage.KEY: {"topics": ["ownership"], "fields": [], "completed": True},
        coverage.PEOPLE_KEY: {"topics": ["missing_roles"], "fields": [], "completed": True},
        consistency.KEY: {"open_roles_are_departments": True},
    }
    return company


def reloaded(company: Company) -> Company:
    conn = FakeConn()
    db.upsert_company(conn, company)
    return db.get_company(conn, company.domain)


def test_every_research_record_survives_the_database():
    before = researched()
    after = reloaded(before)
    assert after.research_outcomes == before.research_outcomes
    assert after.research_evidence == before.research_evidence


def test_what_is_shown_is_the_same_after_reloading():
    before = researched()
    after = reloaded(before)
    assert dossier._people(after) == dossier._people(before)
    assert [p.get("status") for p in dossier._people(after)] == [None, "incoming"]


def test_a_job_checkpoint_keeps_it_too():
    before = researched()
    after = Company.model_validate(before.model_dump(mode="json"))
    assert after.research_outcomes == before.research_outcomes


def test_both_follow_ups_are_recognised_as_done_after_a_restart():
    after = reloaded(researched())
    assert research._stage_outcomes_intact(after, research.PEOPLE_STAGE)
    assert research._stage_outcomes_intact(after, research.GAP_FILL_STAGE)
