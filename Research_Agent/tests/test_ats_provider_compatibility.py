"""Job boards saved by a newer release must not break this one after a rollback.

The release after this one reads UKG Pro Recruiting, Recruitee and Breezy boards and
stores "ukg", "recruitee", "breezy" or "adp" as the provider on companies and job postings.
Without accepting those values this release cannot load those rows at all (company
page, rescore and exports fail for the company). The same was done for Oracle in
``test_oracle_record_compatibility.py``.

This file needs nothing but ``csg.db`` and ``csg.models``, so it is the test shipped
with the compatibility release that goes out *before* the job-discovery release.
"""

from __future__ import annotations

import typing

import pytest
from pydantic import ValidationError

from csg import ats, db
from csg.models import AtsProvider

SEEN = "2026-12-12T00:00:00+00:00"
NEW_PROVIDERS = {
    "ukg": "netspi.rec.pro.ukg.net/NET1500NSPI/944d4e9c-f503-4e74-bb8b-f79214e2a5e1",
    "recruitee": "example",
    "breezy": "example",
    "adp": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
}


def _company_row(provider: str, token: str, detected_by: str = "careers_page") -> dict:
    return {"domain": "example.com", "name": "Example", "first_seen": SEEN,
            "ats_provider": provider, "ats_token": token, "ats_detected_by": detected_by}


def _posting_row(provider: str) -> dict:
    return {"domain": "example.com", "ats_provider": provider, "source": "ats", "external_id": "1001",
            "title": "Software Engineer", "first_seen": SEEN, "last_seen": SEEN}


class _Rows:
    def __init__(self, **tables):
        self.tables = tables

    def select(self, table, **_params):
        return [dict(row) for row in self.tables.get(table, [])]


@pytest.mark.parametrize("provider,token", NEW_PROVIDERS.items())
def test_a_company_with_the_new_board_loads(provider, token):
    company = db.get_company(_Rows(companies=[_company_row(provider, token)]), "example.com")
    assert (company.ats_provider, company.ats_token) == (provider, token)


@pytest.mark.parametrize("provider,token", NEW_PROVIDERS.items())
def test_a_company_whose_board_was_only_cited_loads(provider, token):
    # the next release also records how a board was found: "cited_source" is an ordinary string here
    company = db.get_company(_Rows(companies=[_company_row(provider, token, "cited_source")]), "example.com")
    assert (company.ats_provider, company.ats_detected_by) == (provider, "cited_source")


@pytest.mark.parametrize("provider", NEW_PROVIDERS)
def test_its_job_postings_load(provider):
    postings = db.get_postings(_Rows(job_postings=[_posting_row(provider)]), "example.com")
    assert [(p.ats_provider, p.title) for p in postings] == [(provider, "Software Engineer")]


def test_one_company_with_a_new_board_does_not_break_a_list_of_companies():
    rows = [_company_row(provider, token) | {"domain": f"{provider}.com"} for provider, token in NEW_PROVIDERS.items()]
    other = {"domain": "other.com", "name": "Other", "first_seen": SEEN, "ats_provider": "greenhouse"}
    wanted = [row["domain"] for row in rows] + ["other.com"]
    assert sorted(db.companies_by_domain(_Rows(companies=[*rows, other]), wanted)) == sorted(wanted)


def test_an_unknown_provider_is_still_refused():
    with pytest.raises(ValidationError):
        db.get_company(_Rows(companies=[_company_row("not_a_board", "x")]), "example.com")


def test_every_board_this_release_reads_is_a_value_the_models_accept():
    """A provider added to the detector without being added to the model would save rows
    this very release cannot load back."""
    assert set(ats.ADAPTERS) <= set(typing.get_args(AtsProvider))
