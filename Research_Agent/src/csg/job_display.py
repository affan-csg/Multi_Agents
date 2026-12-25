"""How a person is told where an opening came from and what its link is.

Every posting keeps its own provenance (``source``, ``ats_provider`` and the validation record's
``discovered_via``). This module only turns that into words:

* ``posting_source_label``: Greenhouse, Workday, Careers page, Google Search ...
* ``posting_url_kind``: ``job`` (the opening's own page), ``listing`` (a page that lists openings,
  never to be shown as a job link) or ``none``.
* ``discovery_source_label``: the same for a company, from its stored ATS and discovery method.

The Dashboard keeps the same names in ``Dashboard/src/jobDiscovery.ts``;
``tests/test_job_display.py`` fails when either side drifts.
"""

from __future__ import annotations

from typing import Any, Optional
from .urls import safe_urlparse as urlparse

from .job_links import Anchor, is_job_link
from .models import JobPosting

PROVIDER_NAMES: dict[str, str] = {
    "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workday": "Workday",
    "smartrecruiters": "SmartRecruiters", "workable": "Workable", "bamboohr": "BambooHR",
    "rippling": "Rippling", "oracle": "Oracle Recruiting", "ukg": "UKG Pro Recruiting",
    "recruitee": "Recruitee", "breezy": "Breezy", "adp": "ADP Workforce Now",
    "gem": "Gem", "jazzhr": "JazzHR", "trinet": "TriNet Hire",
    "pinpoint": "Pinpoint", "applicantpro": "ApplicantPro", "paylocity": "Paylocity",
}
# Boards whose openings are all read from one board address: nothing confirms an opening has a page of its own,
# so that address is shown as the listing it is (ADP's career center is a script application whose deep link
# could not be verified).
LISTING_ONLY_PROVIDERS = frozenset({"adp"})
CAREERS_PAGE = "Careers page"
GOOGLE_SEARCH = "Google Search"
RESEARCH_LEAD = "Research lead"

URL_JOB, URL_LISTING, URL_NONE = "job", "listing", "none"


def provider_name(provider: Optional[str]) -> Optional[str]:
    if not provider:
        return None
    return PROVIDER_NAMES.get(provider.lower(), provider[:1].upper() + provider[1:])


def discovery_source_label(ats_provider: Optional[str], method: Optional[str]) -> Optional[str]:
    """Where a company's open roles were found, or None when nothing was found."""
    if ats_provider:
        return provider_name(ats_provider)
    return {"careers_page": CAREERS_PAGE, "web_search": GOOGLE_SEARCH}.get(method or "")


def _found_via(posting: JobPosting) -> Optional[str]:
    validation = posting.raw.get("_csg_validation") if isinstance(posting.raw, dict) else None
    return validation.get("discovered_via") if isinstance(validation, dict) else None


def posting_source_label(posting: JobPosting) -> str:
    """The source the opening was actually found through, not where it happens to be stored."""
    if posting.source == "ats":
        return provider_name(posting.ats_provider) or "Job board"
    via = _found_via(posting)
    if via == "grounded_search":
        return GOOGLE_SEARCH
    if posting.source == "web_search":
        return RESEARCH_LEAD if via in (None, "research_stage") else GOOGLE_SEARCH
    return CAREERS_PAGE


def posting_url_kind(posting: JobPosting) -> str:
    """Whether the address is the opening's own page or only a page that lists openings."""
    url = (posting.url or "").strip()
    if urlparse(url).scheme not in ("http", "https"):
        return URL_NONE
    if posting.source == "ats":
        return URL_LISTING if (posting.ats_provider or "") in LISTING_ONLY_PROVIDERS else URL_JOB
    external_id = posting.external_id or ""
    if external_id.startswith("entry:"):
        return URL_LISTING
    if external_id.startswith("link:"):
        return URL_JOB
    base, _, fragment = url.partition("#")
    return URL_JOB if is_job_link(Anchor(base, (posting.title,), fragment)) else URL_LISTING


def describe_posting(posting: JobPosting) -> dict[str, Any]:
    return {"source_label": posting_source_label(posting), "url_kind": posting_url_kind(posting)}
