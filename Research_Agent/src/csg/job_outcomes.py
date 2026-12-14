"""Readable names for how job discovery concluded.

``jobs_discovery`` records its conclusion as a machine slug (``outcome=...``) at the head of
the company's job-discovery notes, in ``research_outcomes._job_discovery`` and in the run's
``job_discovery_outcomes``. The slug stays what is stored (history and API compatibility); a
person reading a note, a hand-off reason, a PDF or the command line is shown the label.

No imports on purpose: the hand-off, the exports and the CLI all use it. The Dashboard keeps
the same wording in ``Dashboard/src/jobDiscovery.ts``; ``tests/test_job_outcomes.py`` fails
when either side drifts.
"""

from __future__ import annotations

import re

OUTCOME_LABELS: dict[str, str] = {
    "verified_ats": "Verified: open roles read from the company's job board",
    "verified_careers_page": "Verified: open roles confirmed on the company's own careers pages",
    "verified_grounded_search": "Verified: open roles found by a grounded web search and confirmed on the employer's own source",
    "no_open_jobs_found": "No open roles found",
    "incomplete_sources_inaccessible": "Incomplete: no open role was confirmed (a source may have been unreadable, or the web search was not run)",
    "failed_technical_error": "Technical failure: job discovery hit an error before it could finish",
}

_LEADING_SLUG = re.compile(r"^\s*outcome=([a-z_]+)\s*(?:;\s*)?")


def outcome_label(slug: str | None) -> str | None:
    """The readable label for an outcome slug, or None for one this version does not know."""
    return OUTCOME_LABELS.get(slug or "")


def readable_notes(notes: str | None) -> str | None:
    """Job-discovery notes with the leading ``outcome=slug`` shown as its label.

    A slug this version does not know is spelled out in words, never shown raw. Notes without
    one (an older record) are returned as they are."""
    if not notes:
        return notes
    match = _LEADING_SLUG.match(notes)
    if not match:
        return notes
    slug = match.group(1)
    label = outcome_label(slug) or slug.replace("_", " ").capitalize()
    rest = notes[match.end():].strip()
    return f"{label}. {rest}" if rest else f"{label}."
