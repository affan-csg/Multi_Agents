"""Tests for the multi-level job discovery fallback (jobs_discovery.py).

Covers the chain ATS -> careers_page -> web_search -> UNKNOWN and the
specific failure-mode requirement that started this work: an unsupported or
undetectable ATS must never be scored as "zero hiring need" -- it must
either recover real job data from a fallback method, or land on
hiring_signal="unknown" rather than a confirmed zero.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from csg import jobs_discovery
from csg.jobs_discovery import discover_jobs
from csg.models import Company, JobPosting


class FakeFetcher:
    """Same minimal stand-in used across test_ats_detect.py / test_ats_rippling.py."""

    def __init__(self, gets: dict[str, tuple[int, str]] | None = None,
                 jsons: dict[str, tuple[int, object]] | None = None,
                 raise_on: dict[str, Exception] | None = None):
        self.gets = gets or {}
        self.jsons = jsons or {}
        self.raise_on = raise_on or {}
        self.get_calls: list[str] = []

    async def get(self, url: str) -> tuple[int, str]:
        self.get_calls.append(url)
        if url in self.raise_on:
            raise self.raise_on[url]
        return self.gets.get(url, (404, ""))

    async def get_json(self, url: str) -> tuple[int, object]:
        if url in self.raise_on:
            raise self.raise_on[url]
        return self.jsons.get(url, (404, {}))

    async def post_json(self, url: str, json_body: dict) -> tuple[int, object]:
        return (404, {})


def _company(domain: str = "acme.com", name: str = "Acme") -> Company:
    return Company(domain=domain, name=name)


def _job_page(title: str) -> tuple[int, str]:
    """A live job page: the title as heading and a way to apply."""
    return 200, f"<html><h1>{title}</h1><p>What you will do.</p><a href='#apply'>Apply Now</a></html>"



# --------------------------------------------------------------------------
# 1. ATS detected -> jobs found
# --------------------------------------------------------------------------

def test_ats_detected_and_jobs_found():
    gh_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    jobs_payload = {"jobs": [
        {"id": 1, "title": "Backend Engineer", "location": {"name": "Remote"},
         "departments": [{"name": "Engineering"}], "absolute_url": "https://x/1"},
    ]}
    fetcher = FakeFetcher(jsons={gh_url: (200, jobs_payload)})
    ats_result = ("greenhouse", "acme", "careers_page", "https://acme.com/careers")

    result = asyncio.run(discover_jobs(fetcher, _company(), ats_result))

    assert result.method == "ats"
    assert result.hiring_signal == "confirmed"
    assert result.source == "greenhouse"
    assert len(result.postings) == 1
    assert result.postings[0].source == "ats"
    assert result.postings[0].ats_provider == "greenhouse"


def test_verified_empty_ats_board_is_not_confirmed_hiring():
    """A 200 with an empty BambooHR result is a valid empty board, not proof
    of active hiring. It must be distinct from both "confirmed open roles"
    and "provider unavailable/unknown"."""
    url = "https://acme.bamboohr.com/careers/list"
    fetcher = FakeFetcher(jsons={url: (200, {"meta": {"totalCount": 0}, "result": []})})
    ats_result = ("bamboohr", "acme", "careers_page", "https://acme.com/careers")

    result = asyncio.run(discover_jobs(fetcher, _company(), ats_result))

    assert result.method == "ats"
    assert result.postings == []
    assert result.hiring_signal == "none"
    assert result.ats_provider == "bamboohr"
    assert "no open postings" in (result.notes or "")


# --------------------------------------------------------------------------
# 2. No ATS -> careers page -> jobs found
# --------------------------------------------------------------------------

def test_no_ats_careers_page_scrape_finds_jobs():
    careers_url = "https://acme.com/careers"
    body = (
        '<html><body>'
        '<a href="/careers/senior-backend-engineer">Senior Backend Engineer</a>'
        '<a href="/careers/product-manager">Product Manager</a>'
        '<a href="/about">About</a>'
        '</body></html>'
    )
    fetcher = FakeFetcher(gets={
        careers_url: (200, body),
        "https://acme.com/careers/senior-backend-engineer": _job_page("Senior Backend Engineer"),
        "https://acme.com/careers/product-manager": _job_page("Product Manager"),
    })

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "careers_page"
    assert result.hiring_signal == "confirmed"
    assert len(result.postings) == 2
    titles = {p.title for p in result.postings}
    assert "Senior Backend Engineer" in titles
    assert all(p.source == "careers_page" for p in result.postings)
    assert all(p.ats_provider is None for p in result.postings)
    assert all(jobs_discovery.is_scoring_eligible(p) for p in result.postings)


def test_careers_page_rejects_off_domain_job_links():
    careers_url = "https://acme.com/careers"
    body = '<a href="https://jobs.other-company.com/jobs/platform-engineer">Platform Engineer</a>'
    fetcher = FakeFetcher(gets={careers_url: (200, body)})

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.postings == []
    assert result.hiring_signal == "unknown"


def test_careers_page_jsonld_jobposting_parsed():
    careers_url = "https://acme.com/careers"
    jsonld = {
        "@type": "JobPosting",
        "title": "Staff Data Engineer",
        "identifier": {"value": "REQ-42"},
        "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX"}},
        "employmentType": "FULL_TIME",
        "url": "https://acme.com/careers/staff-data-engineer",
    }
    body = f'<html><script type="application/ld+json">{json.dumps(jsonld)}</script></html>'
    fetcher = FakeFetcher(gets={careers_url: (200, body)})

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "careers_page"
    assert len(result.postings) == 1
    p = result.postings[0]
    assert p.title == "Staff Data Engineer"
    assert p.external_id == "REQ-42"
    assert p.location == "Austin, TX"
    assert p.employment_type == "FULL_TIME"
    assert jobs_discovery.is_scoring_eligible(p)


def test_careers_page_rejects_jsonld_for_different_employer():
    careers_url = "https://acme.com/careers"
    jsonld = {
        "@type": "JobPosting", "title": "Engineer", "identifier": "REQ-9",
        "hiringOrganization": {"name": "Other Company"},
        "url": "https://jobs.other-company.com/engineer",
    }
    body = f'<script type="application/ld+json">{json.dumps(jsonld)}</script>'
    fetcher = FakeFetcher(gets={careers_url: (200, body)})

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.postings == []


# --------------------------------------------------------------------------
# 3. No ATS -> careers page fails/empty -> external search -> jobs found
# --------------------------------------------------------------------------

def test_no_ats_careers_empty_does_not_call_external_search(monkeypatch):
    fetcher = FakeFetcher()  # every careers path 404s

    async def fake_search(domain, name):
        pytest.fail("External search must not be used as an automatic job-search fallback")

    monkeypatch.setattr("csg.jobs_discovery._search_jobs_external", fake_search)

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "unknown"
    assert result.hiring_signal == "unknown"
    assert result.postings == []


# --------------------------------------------------------------------------
# 4. Unsupported ATS (detect() returns None) -> fallback continues
# --------------------------------------------------------------------------

def test_unsupported_ats_continues_to_fallback():
    # ats_result is None (as ats.detect() returns for an unsupported/undetectable
    # platform, e.g. Phenom/iCIMS) -- must not short-circuit to zero.
    careers_url = "https://acme.com/careers"
    body = '<a href="/jobs/site-reliability-engineer">Site Reliability Engineer</a>'
    fetcher = FakeFetcher(gets={careers_url: (200, body),
                                "https://acme.com/jobs/site-reliability-engineer":
                                    _job_page("Site Reliability Engineer")})

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "careers_page"
    assert len(result.postings) == 1


# --------------------------------------------------------------------------
# 5. ATS fetch timeout/error -> fallback continues
# --------------------------------------------------------------------------

def test_ats_fetch_error_continues_to_careers_page():
    gh_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    careers_url = "https://acme.com/careers"
    body = '<a href="/careers/backend-engineer">Backend Engineer</a>'
    fetcher = FakeFetcher(
        raise_on={gh_url: httpx.ConnectTimeout("timed out")},
        gets={careers_url: (200, body),
              "https://acme.com/careers/backend-engineer": _job_page("Backend Engineer")},
    )
    ats_result = ("greenhouse", "acme", "careers_page", careers_url)

    result = asyncio.run(discover_jobs(fetcher, _company(), ats_result))

    assert result.method == "careers_page"
    assert len(result.postings) == 1
    assert "ATS fetch failed" in (result.notes or "")


# --------------------------------------------------------------------------
# 6. Search/API 429 -> retry/fallback continues (no unhandled exception)
# --------------------------------------------------------------------------

def test_all_methods_exhausted_yields_unknown_not_zero(monkeypatch):
    fetcher = FakeFetcher()  # no ATS, careers pages all 404

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "unknown"
    assert result.hiring_signal == "unknown"
    assert result.postings == []
    assert result.notes  # a failure reason is always recorded for UNKNOWN
    assert "ATS not detected" in result.notes


def test_careers_page_reachable_but_empty_is_still_unknown_after_search_fails(monkeypatch):
    careers_url = "https://acme.com/careers"
    fetcher = FakeFetcher(gets={careers_url: (200, "<html><body>Nothing here.</body></html>")})

    result = asyncio.run(discover_jobs(fetcher, _company(), None))

    assert result.method == "unknown"
    assert result.hiring_signal == "unknown"
    assert "no jobs found" in result.notes or "disabled" in result.notes



