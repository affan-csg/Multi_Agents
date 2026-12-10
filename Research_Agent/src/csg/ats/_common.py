"""Shared parsing helpers for ATS adapters."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any, Optional

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def strip_html(raw: Optional[str], limit: int = 6000) -> str:
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", html.unescape(str(raw)))
    return _WS_RE.sub(" ", text).strip()[:limit]


class Listing(list):
    """Postings read from a board, with what the board says it holds.

    ``reported_total`` is the board's own count of openings and ``listed`` how
    many of them were read. A listing that read fewer is incomplete and has to
    be reported as such, never presented as every opening.
    """

    def __init__(self, postings: Any = (), *, reported_total: Optional[int] = None,
                 listed: Optional[int] = None, url: Optional[str] = None) -> None:
        super().__init__(postings)
        self.reported_total = reported_total
        self.listed = len(self) if listed is None else listed
        self.url = url

    @property
    def complete(self) -> bool:
        return not self.reported_total or self.listed >= self.reported_total


def parse_dt(value: Any) -> Optional[datetime]:
    """Accept ISO strings and epoch millis/seconds; return naive UTC."""
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        s = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    return None


def first_of(d: dict[str, Any], *keys: str) -> Any:
    """Return the first present, non-empty value among keys."""
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None
