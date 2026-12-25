"""Tests for the ApplicantPro adapter.

Shapes taken from a real tenant read live 2026-12-24 (``carnow``): the board
listing is JS-rendered, so openings are read from the server-rendered
``/sitemap.xml`` (job URLs) and each ``/jobs/<id>`` page's JSON-LD JobPosting.
"""

from __future__ import annotations

import asyncio

from csg.ats import applicantpro


class FakeFetcher:
    """get_page(url) -> (status, body, final_url) from a dict."""

    def __init__(self, pages: dict[str, tuple[int, str]]):
        self.pages = pages
        self.requested: list[str] = []

    async def get_page(self, url: str):
        self.requested.append(url)
        status, body = self.pages.get(url, (404, ""))
        return status, body, url


_SITEMAP = """<?xml version="1.0"?><urlset>
<url><loc>https://carnow.applicantpro.com/jobs/</loc></url>
<url><loc>https://carnow.applicantpro.com/jobs/4301456</loc></url>
<url><loc>https://carnow.applicantpro.com/jobs/4301537</loc></url>
</urlset>"""

def _job_page(title, city, region, etype="FULL_TIME", date="2026-12-09"):
    return (200, f"""<html><head><script type="application/ld+json">
    {{"@type":"JobPosting","title":"{title}","datePosted":"{date}","employmentType":"{etype}",
      "jobLocation":{{"@type":"Place","address":{{"@type":"PostalAddress",
      "addressLocality":"{city}","addressRegion":"{region}","addressCountry":"US"}}}}}}
    </script></head><body>ok</body></html>""")


def test_verify_true_when_sitemap_names_the_tenant():
    f = FakeFetcher({applicantpro.sitemap_url("carnow"): (200, _SITEMAP)})
    assert asyncio.run(applicantpro.verify(f, "carnow")) is True


def test_verify_false_on_missing_sitemap():
    f = FakeFetcher({applicantpro.sitemap_url("carnow"): (404, "")})
    assert asyncio.run(applicantpro.verify(f, "carnow")) is False


def test_verify_false_on_parked_sitemap_not_naming_tenant():
    f = FakeFetcher({applicantpro.sitemap_url("carnow"): (200, "<urlset><url><loc>https://other.example/</loc></url></urlset>")})
    assert asyncio.run(applicantpro.verify(f, "carnow")) is False


def test_fetch_reads_sitemap_then_each_job_jsonld():
    pages = {
        applicantpro.sitemap_url("carnow"): (200, _SITEMAP),
        applicantpro.job_url("carnow", "4301456"): _job_page("Regional Sales Manager", "Atlanta", "GA"),
        applicantpro.job_url("carnow", "4301537"): _job_page("Strategic Account Manager", "Dallas", "TX", "PART_TIME"),
    }
    f = FakeFetcher(pages)
    listing = asyncio.run(applicantpro.fetch(f, "carnow.com", "carnow"))
    assert len(listing) == 2
    assert listing.reported_total == 2 and listing.complete
    by_title = {p.title: p for p in listing}
    sm = by_title["Regional Sales Manager"]
    assert sm.external_id == "4301456"
    assert sm.location == "Atlanta, GA, US"
    assert sm.employment_type == "Full Time"
    assert sm.ats_provider == "applicantpro"
    assert sm.url == "https://carnow.applicantpro.com/jobs/4301456"
    assert by_title["Strategic Account Manager"].employment_type == "Part Time"


def test_fetch_drops_stale_sitemap_entry_with_no_jobposting():
    pages = {
        applicantpro.sitemap_url("carnow"): (200, _SITEMAP),
        applicantpro.job_url("carnow", "4301456"): _job_page("Live Role", "Atlanta", "GA"),
        applicantpro.job_url("carnow", "4301537"): (200, "<html><body>This job has been filled</body></html>"),
    }
    f = FakeFetcher(pages)
    listing = asyncio.run(applicantpro.fetch(f, "carnow.com", "carnow"))
    assert [p.title for p in listing] == ["Live Role"]
    # the sitemap claimed 2; only 1 confirmed -> incomplete
    assert listing.reported_total == 2 and not listing.complete


def test_fetch_unreadable_when_sitemap_refused():
    f = FakeFetcher({applicantpro.sitemap_url("carnow"): (403, "")})
    listing = asyncio.run(applicantpro.fetch(f, "carnow.com", "carnow"))
    assert list(listing) == [] and listing.unreadable is True


def test_fetch_unreadable_when_listed_jobs_cannot_be_read():
    """A sitemap that lists openings whose pages all fail is not an empty board."""
    sitemap = (f"<urlset><url><loc>https://carnow.applicantpro.com/jobs/1</loc></url></urlset>")
    f = FakeFetcher({applicantpro.sitemap_url("carnow"): (200, sitemap)})
    listing = asyncio.run(applicantpro.fetch(f, "carnow.com", "carnow"))
    assert len(listing) == 0 and listing.unreadable and listing.reported_total == 1
