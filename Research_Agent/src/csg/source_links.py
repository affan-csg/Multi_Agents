"""Whether the pages the research cites still open.

A cited page can be gone by the time a person clicks it, and a model sometimes
writes an address that never existed. Each cited address is requested once, with
no model call. Only a page the server says is not there (404 or 410) is marked.
A page that refuses automated reading, times out or returns a server error is
left alone, because it may well open for a person.

Nothing is removed: the value, its evidence and the address stay on the record.
A reader is shown another source for the same field where there is one, and is
told that the page no longer opens where there is not.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any

KEY = "_source_links"
# Reading a cited page costs no model request. RESEARCH_CHECK_LINKS=false skips it.
ENABLED = os.environ.get("RESEARCH_CHECK_LINKS", "true").lower() not in {"0", "false", "no"}
GONE = frozenset({404, 410})
MAX_LINKS = 80
_BUDGET_SECONDS = 45.0
_STORED_FACTS = ("headquarters", "company_type", "business_category", "employee_count", "revenue", "funding")


def cited_urls(company: Any) -> list[str]:
    """Every address a reader could be sent to, evidence first."""
    urls: list[Any] = []
    for item in company.research_evidence or []:
        if isinstance(item, dict):
            urls.append(item.get("source_url"))
    for name in _STORED_FACTS:
        urls.append(getattr(getattr(company, name, None), "url", None))
    for field, outcome in (company.research_outcomes or {}).items():
        if field.startswith("_") or not isinstance(outcome, dict):
            continue
        urls.append(outcome.get("source_url"))
        found = outcome.get("candidate")
        if isinstance(found, dict):
            urls.append(found.get("source_url"))
    return list(dict.fromkeys(u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))))


def dead(company: Any) -> frozenset[str]:
    """Addresses found to be gone."""
    held = (company.research_outcomes or {}).get(KEY)
    return frozenset(held.get("dead") or {}) if isinstance(held, dict) else frozenset()


async def check(company: Any, *, reader: Any = None) -> list[str]:
    """Request each cited address and record the ones that are gone. Returns them."""
    from . import page_confirmation

    if not ENABLED:
        return []
    urls = cited_urls(company)[:MAX_LINKS]
    if not urls:
        return []
    own_reader = reader is None
    reader = reader or page_confirmation.PageReader()
    gone: dict[str, int] = {}
    answered = 0
    try:
        tasks = {url: reader.read(url) for url in urls}
        await asyncio.wait(tasks.values(), timeout=_BUDGET_SECONDS)
        for url, task in tasks.items():
            if not task.done() or task.cancelled():
                task.cancel()
                continue
            status = task.result().status
            if status:
                answered += 1
            if status in GONE:
                gone[url] = status
    finally:
        if own_reader:
            await reader.__aexit__(None, None, None)
    if answered:
        company.research_outcomes[KEY] = {
            "dead": gone, "checked": answered, "not_checked": len(urls) - answered,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    return list(gone)
