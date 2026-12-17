"""Research and Outreach each carry the rules for "is this person worth writing to about recruiting?".

They are separate packages that must not import each other, so the rules are copied. This test fails the moment the
two copies disagree about any title, so the copy can never silently drift. (Needs both packages installed.)
"""

from __future__ import annotations

import inspect

import pytest

pytest.importorskip("csg")
pytest.importorskip("outreach")

from csg import contact_relevance as research  # noqa: E402
from outreach import recipients as outreach  # noqa: E402

TITLES = [
    "Chief Talent Officer", "Head of Talent Acquisition", "Global Head of Recruiting",
    "Senior Director, Talent Acquisition", "Director of Technical Recruiting", "Vice President, Talent",
    "Recruiting Manager", "Talent Acquisition Manager", "Senior Manager, Recruiting Operations",
    "Talent Acquisition Lead", "Recruiting Team Lead", "Senior Recruiter", "Senior Talent Acquisition Partner",
    "Technical Recruiter", "Recruiter", "Recruiting Coordinator", "Sourcer",
    "Vice President of Talent & Culture", "Senior Director, Talent & Culture", "Director, People & Culture",
    "Chief People Officer", "Chief Human Resources Officer", "Vice President of Human Resources", "Head of HR",
    "HR Director", "Director of Human Resources", "Director, HR Operations", "HR Manager", "Senior HR Business Partner",
    "HR Business Partner", "HR Generalist", "HR Specialist", "People Programs Partner", "Director of People Operations",
    "Benefits Specialist", "Benefits Manager", "Global Benefits Manager", "Compensation Manager",
    "Vice President, Compensation and Benefits", "Payroll Manager", "Total Rewards Director", "Learning & Development Lead",
    "Diversity, Equity & Inclusion Manager", "Employee Relations Partner",
    "Chief Technology Officer", "CTO", "VP of Engineering", "Director of Engineering", "Engineering Manager",
    "Software Engineer", "Engineering Intern", "Head of Procurement", "Vendor Management Lead",
    "Chief Executive Officer", "Founder", "Co-Founder & CEO", "Managing Director", "President",
    "Vice President, Product Monetization", "VP Sales", "Director of Sales", "Chief Marketing Officer", "Threat Analyst",
    "Chief of Staff", "Legal and Compliance Intern", "", None,
]


def fields(r):
    return (r.score, r.category, r.suitable, r.why)


@pytest.mark.parametrize("title", TITLES)
def test_both_packages_judge_every_title_the_same(title):
    contact = {"position": title}
    assert fields(research.classify(contact)) == fields(outreach.classify(contact))


@pytest.mark.parametrize("department", ["hr", "it", None, "executive"])
def test_a_missing_title_falls_back_to_the_department_in_both(department):
    contact = {"position": None, "department": department}
    assert fields(research.classify(contact)) == fields(outreach.classify(contact))


def test_the_two_orderings_agree():
    contacts = [
        {"email": "a@x.co", "position": "Benefits Manager", "verification": "valid", "seniority": "senior"},
        {"email": "b@x.co", "position": "Senior Recruiter", "verification": "accept_all", "seniority": "senior"},
        {"email": "c@x.co", "position": "Director of Talent Acquisition", "verification": "valid", "seniority": "executive"},
        {"email": "d@x.co", "position": "VP Sales", "verification": "valid", "seniority": "executive"},
    ]
    assert [c["email"] for c in research.annotate(contacts)] == [
        c["email"] for c in sorted(contacts, key=outreach.rank_key, reverse=True)]


def test_the_suitability_threshold_is_the_same():
    assert research.SUITABLE_MIN == outreach.SUITABLE_MIN
    src_a, src_b = inspect.getsource(research.classify), inspect.getsource(outreach.classify)
    assert src_a == src_b
