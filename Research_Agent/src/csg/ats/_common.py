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
    be reported as such, never presented as every opening. An empty listing that
    ``unreadable`` marks was not read at all, which is different from a board that
    has no openings.
    """

    def __init__(self, postings: Any = (), *, reported_total: Optional[int] = None,
                 listed: Optional[int] = None, url: Optional[str] = None, unreadable: bool = False,
                 malformed: bool = False) -> None:
        super().__init__(postings)
        self.reported_total = reported_total
        self.listed = len(self) if listed is None else listed
        self.url = url
        # True when the board refused the read, throttled it or was down and nothing came back:
        # an empty listing then says nothing about whether the board has openings.
        self.unreadable = unreadable or malformed
        # True when the board answered but not in the shape it documents (a page that is not the board, a body
        # that is not its feed): nothing could be extracted, which says nothing about whether it has openings.
        self.malformed = malformed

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


_SLASH_DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")


def _calendar_date(year: int, month: int, day: int) -> Optional[datetime]:
    try:
        return datetime(year, month, day) if year >= 2000 else None
    except ValueError:
        return None


def parse_listed_date(value: Any) -> Optional[datetime]:
    """A date a careers page prints for a job, as naive UTC: an ISO value, or text around a date
    such as ``"Posting Date: 11/19/2026"``.

    A slashed date is read only when its order is certain. A number above 12 cannot be a month
    (``11/19/2026`` is month first, ``19/11/2026`` day first) and two equal numbers read the same
    either way (``03/03/2026``). ``03/04/2026`` is 4 March or 3 April and the text does not say
    which, so it is no date: a guessed date could move a job across the freshness cut-off.
    Text with no date, an impossible one, or an ambiguous one is None."""
    parsed = parse_dt(value)
    if parsed is not None or not isinstance(value, str):
        return parsed
    iso = _ISO_DATE.search(value)
    if iso:
        return _calendar_date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    slash = _SLASH_DATE.search(value)
    if not slash:
        return None
    first, second, year = int(slash.group(1)), int(slash.group(2)), int(slash.group(3))
    if first > 12:
        return _calendar_date(year, second, first)
    if second > 12 or first == second:
        return _calendar_date(year, first, second)
    return None


def first_of(d: dict[str, Any], *keys: str) -> Any:
    """Return the first present, non-empty value among keys."""
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None
