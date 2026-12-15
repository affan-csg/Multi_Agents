"""Job boards saved by a newer release must not break this one after a rollback.

The release after this one reads UKG Pro Recruiting, Recruitee and Breezy boards and
stores "ukg", "recruitee", "breezy" or "adp" as the provider on companies and job postings.
Without accepting those values this release cannot load those rows at all (company
page, rescore and exports fail for the company). The same was done for Oracle in
``test_oracle_record_compatibility.py``.

ADP was added to the readers and the detector in the same release (efb49ce), with no
compatibility release before it, so the release before that one cannot load an "adp" row.
The last part of this file makes reading wider than writing, so that from this release on a
provider saved by a later release loads here without one.
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from csg import ats, db
from csg.models import KNOWN_ATS_PROVIDERS, Company, JobPosting
from jobweb import Web, company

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


@pytest.mark.parametrize("value", ["Not A Board!", "", "x", "../etc", "careers_page", "web_search", "ats",
                                   "unknown", "a" * 41, "Greenhouse"])
def test_a_value_that_is_not_a_provider_name_is_still_refused(value):
    with pytest.raises(ValidationError):
        db.get_company(_Rows(companies=[_company_row(value, "x")]), "example.com")


def test_every_board_this_release_reads_is_a_value_the_models_accept():
    """A provider added to the detector without being added to the model would save rows
    this very release cannot load back."""
    assert set(ats.ADAPTERS) <= KNOWN_ATS_PROVIDERS


# --------------------------------------------------------------------------
# A provider a *newer* release saved. ADP shipped (efb49ce) without the compatibility release the earlier
# providers had, so the release before it cannot load an "adp" row. From this release on, a row saved by a
# later release with a provider this one does not know loads, keeps its value and is never read as a board,
# so the next provider does not need a compatibility release first.
# --------------------------------------------------------------------------

LATER = "teamtailor"            # any well-formed name this release has no adapter for
assert LATER not in KNOWN_ATS_PROVIDERS


def test_a_company_with_a_board_from_a_later_release_loads_with_its_value_kept():
    company_ = db.get_company(_Rows(companies=[_company_row(LATER, "acme")]), "example.com")
    assert (company_.ats_provider, company_.ats_token) == (LATER, "acme")


def test_postings_from_a_later_release_load_and_the_no_ats_sources_still_map_to_none():
    rows = [_posting_row(LATER),
            _posting_row("careers_page") | {"source": "careers_page", "external_id": "2"},
            _posting_row("web_search") | {"source": "web_search", "external_id": "3"}]
    postings = db.get_postings(_Rows(job_postings=rows), "example.com")
    assert [(p.ats_provider, p.source) for p in postings] == [(LATER, "ats"), (None, "careers_page"),
                                                              (None, "web_search")]


def test_a_list_with_one_later_board_still_loads_every_company():
    rows = [_company_row(LATER, "acme") | {"domain": "later.com"},
            _company_row("adp", NEW_PROVIDERS["adp"]) | {"domain": "adp.com"},
            {"domain": "other.com", "name": "Other", "first_seen": SEEN, "ats_provider": "greenhouse"}]
    wanted = ["later.com", "adp.com", "other.com"]
    assert sorted(db.companies_by_domain(_Rows(companies=rows), wanted)) == sorted(wanted)


@pytest.mark.parametrize("provider", ["adp", LATER])
def test_a_checkpoint_or_snapshot_holding_the_provider_loads_and_round_trips(provider):
    saved = Company(domain="example.com", name="Example", ats_provider=provider, ats_token="t").model_dump(mode="json")
    again = Company.model_validate(saved)
    assert again.ats_provider == provider and again.model_dump(mode="json") == saved
    posting = JobPosting(domain="example.com", ats_provider=provider, external_id="1", title="Engineer")
    assert JobPosting.model_validate(posting.model_dump(mode="json")).ats_provider == provider


class _Writes(_Rows):
    def __init__(self, **tables):
        super().__init__(**tables)
        self.upserts: list[tuple[str, list]] = []

    def upsert(self, table, rows, **_params):
        self.upserts.append((table, rows if isinstance(rows, list) else [rows]))
        return rows


def test_saving_postings_again_keeps_a_later_providers_value():
    conn = _Writes()
    db.upsert_postings(conn, [JobPosting(domain="example.com", ats_provider=LATER, external_id="1", title="Engineer")])
    written = [row for table, rows in conn.upserts if table == "job_postings" for row in rows]
    assert [row["ats_provider"] for row in written] == [LATER]


def test_a_board_from_a_later_release_is_never_read_by_this_one():
    """No adapter is looked up for it (that would be a KeyError mid-run) and nothing is fetched from it."""
    web = Web()
    co = company("example.com", "Example")
    co.ats_provider, co.ats_token, co.ats_detected_by = LATER, "acme", "careers_page"
    assert asyncio.run(ats.detect_for_company(web, co)) is None
    assert not any(LATER in url for url in web.requested)
