"""What a grounded reply searched, which sources it returned and what it wrote.

Only the JSON at the end of a reply becomes research fields. The searches the
provider ran, the sources it returned and the FINDINGS prose were left in the
job's reply journal, which exists for resuming a job. This keeps a compact,
bounded copy on the company so a missing field can be explained later: never
searched, searched but no source returned, or stated in prose and not mapped.

The trace is a record, never evidence: nothing here is accepted as a fact,
scored, qualified or handed to Outreach.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

# Under research_outcomes; the leading underscore keeps it out of field handling.
KEY = "_grounding_trace"

MAX_QUERIES = 40
MAX_SOURCES = 16
MAX_FINDINGS = 80
_MAX_QUERY_CHARS = 160
_MAX_TITLE_CHARS = 120
# Links are kept whole: a shortened link opens nothing. Anything longer than this
# is not a page address and is left out rather than cut.
_MAX_URL_CHARS = 2000
_MAX_FINDING_CHARS = 320

# "Leadership: Jane Doe is the CEO of Acme (https://acme.com/team)."
_FINDING_LINE = re.compile(r"^[\s*\-#>]*\**\s*([A-Za-z][A-Za-z &/_-]{1,40}?)\**\s*:\s*\**\s*(\S.*)$")
_TRAILING_URL = re.compile(r"\s*\(?\s*(https?://[^\s()]+(?:\([^\s()]*\))?[^\s()]*)\s*\)?\s*\.?\s*$")


def _get(container: Any, *names: str) -> Any:
    for name in names:
        value = container.get(name) if isinstance(container, dict) else getattr(container, name, None)
        if value is not None:
            return value
    return None


def findings_from_text(text: str) -> list[dict[str, str]]:
    """The prose lines written before the JSON, each with the URL it ends with."""
    if not text:
        return []
    cut = len(text)
    for marker in ("```", "\n{", "STEP 2"):
        position = text.find(marker)
        if position != -1:
            cut = min(cut, position)
    findings: list[dict[str, str]] = []
    for line in text[:cut].splitlines():
        match = _FINDING_LINE.match(line.strip())
        if not match:
            continue
        label, sentence = match.group(1).strip(), match.group(2).strip()
        url = ""
        found = _TRAILING_URL.search(sentence)
        if found:
            url = found.group(1).rstrip(".,;")
            sentence = sentence[:found.start()].strip()
        finding = {"label": label, "text": sentence[:_MAX_FINDING_CHARS]}
        if url and len(url) <= _MAX_URL_CHARS:
            finding["url"] = url
        findings.append(finding)
        if len(findings) >= MAX_FINDINGS:
            break
    return findings


def build(
    response: Any, raw_text: str, redirects: Optional[dict[str, str]] = None,
    normalize: Callable[[Any], Optional[str]] = lambda url: url,
) -> dict[str, Any]:
    """The bounded trace of one reply. Empty keys are left out."""
    redirects = redirects or {}

    def real(url: str) -> str:
        return str(redirects.get(normalize(url) or "") or url)

    queries: list[str] = []
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for candidate in _get(response, "candidates") or []:
        metadata = _get(candidate, "grounding_metadata", "groundingMetadata")
        if metadata is None:
            continue
        for query in _get(metadata, "web_search_queries", "webSearchQueries") or []:
            text = str(query or "").strip()[:_MAX_QUERY_CHARS]
            if text and text not in queries and len(queries) < MAX_QUERIES:
                queries.append(text)
        for chunk in _get(metadata, "grounding_chunks", "groundingChunks") or []:
            web = _get(chunk, "web")
            uri = _get(web, "uri") if web is not None else None
            if not isinstance(uri, str) or not uri.strip():
                continue
            url = real(uri.strip())
            if url in seen or len(sources) >= MAX_SOURCES or len(url) > _MAX_URL_CHARS:
                continue
            seen.add(url)
            source = {"url": url}
            title = str(_get(web, "title") or "").strip()[:_MAX_TITLE_CHARS]
            if title:
                source["title"] = title
            sources.append(source)

    findings = findings_from_text(raw_text)
    for finding in findings:
        if finding.get("url"):
            finding["url"] = real(finding["url"])
            if len(finding["url"]) > _MAX_URL_CHARS:
                del finding["url"]
    return {k: v for k, v in (("queries", queries), ("sources", sources), ("findings", findings)) if v}
