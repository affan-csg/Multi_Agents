"""A job board saved by a newer release must not break this one after a rollback.

The next release adds Oracle Recruiting job boards and stores "oracle" as the
provider on companies and job postings. Without accepting that value, this
release cannot load those rows at all.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from csg import db

SEEN = "2026-12-10T00:00:00+00:00"
TOKEN = "example.fa.us2.oraclecloud.com/CX_1"
COMPANY_ROW = {
    "domain": "example.com", "name": "Example", "first_seen": SEEN,
    "ats_provider": "oracle", "ats_token": TOKEN, "ats_detected_by": "careers_page",
}
POSTING_ROW = {
    "domain": "example.com", "ats_provider": "oracle", "source": "ats", "external_id": "1001",
    "title": "Software Engineer", "first_seen": SEEN, "last_seen": SEEN,
}


class _Rows:
    def __init__(self, **tables):
        self.tables = tables

    def select(self, table, **_params):
        return [dict(row) for row in self.tables.get(table, [])]


def test_a_company_with_an_oracle_board_loads():
    company = db.get_company(_Rows(companies=[COMPANY_ROW]), "example.com")
    assert (company.ats_provider, company.ats_token) == ("oracle", TOKEN)


def test_its_job_postings_load():
    postings = db.get_postings(_Rows(job_postings=[POSTING_ROW]), "example.com")
    assert [(p.ats_provider, p.title) for p in postings] == [("oracle", "Software Engineer")]


def test_one_oracle_company_does_not_break_a_list_of_companies():
    other = {"domain": "other.com", "name": "Other", "first_seen": SEEN, "ats_provider": "greenhouse"}
    found = db.companies_by_domain(_Rows(companies=[COMPANY_ROW, other]), ["example.com", "other.com"])
    assert sorted(found) == ["example.com", "other.com"]


def test_a_value_that_is_not_a_provider_name_is_still_refused():
    # A well-formed provider name this release does not know loads (see test_ats_provider_compatibility.py);
    # anything else is still refused.
    with pytest.raises(ValidationError):
        db.get_company(_Rows(companies=[{**COMPANY_ROW, "ats_provider": "Not A Board!"}]), "example.com")
