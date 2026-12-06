"""Headcount claims: a number, or a band the source gave as a band.

"500 to 999 employees" is a statement about a range. Reading it as 500, or as
a figure that disagrees with 700, is the error this module exists to prevent.
"""

from __future__ import annotations

import re
from typing import Any, Optional


def parse_number(text: str) -> Optional[int]:
    """Parse a number from text like '1,200', '~500', '200+', '1.2k', '1200'."""
    if not text:
        return None
    text = text.strip().replace(",", "").replace("+", "").replace("~", "").replace("approximately", "")
    # Handle 'k' suffix (e.g., '1.2k' -> 1200)
    if text.lower().endswith("k"):
        try:
            return int(float(text[:-1]) * 1000)
        except ValueError:
            pass
    try:
        return int(float(text))
    except ValueError:
        return None


def range_bounds(value: Any) -> tuple[float, float] | None:
    if isinstance(value, dict):
        bounds = [range_bounds(item) for item in value.values()]
        numeric_bounds = [item for item in bounds if item is not None]
        if numeric_bounds:
            return min(item[0] for item in numeric_bounds), max(item[1] for item in numeric_bounds)
        return None
    if isinstance(value, (list, tuple)):
        bounds = [range_bounds(item) for item in value]
        numeric_bounds = [item for item in bounds if item is not None]
        if numeric_bounds:
            return min(item[0] for item in numeric_bounds), max(item[1] for item in numeric_bounds)
        return None
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    text = str(value).lower().replace(",", "")
    # A band is two numbers joined by a dash or "to": "500-999", "500 to 999",
    # "1,001 – 5,000". Only that pair is read, so "founded 2018, 500 to 999
    # employees" is the band, not the year.
    band = re.search(
        r"(\d+(?:\.\d+)?\s*k?)\s*(?:-|–|—|\bto\b)\s*(\d+(?:\.\d+)?\s*k?)(\s*\+)?", text)
    if band:
        first, second = parse_number(band.group(1).strip()), parse_number(band.group(2).strip())
        if first is not None and second is not None:
            return float(min(first, second)), float(max(first, second))
    matches = re.findall(r"\d+(?:\.\d+)?\s*k?", text)
    numbers = [float(parse_number(item.strip())) for item in matches if parse_number(item.strip()) is not None]
    if not numbers:
        return None
    number = numbers[0]
    if "+" in text:
        return number, float("inf")
    return number, number


def bounds_disagree(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """Two stated headcounts disagree only if their ranges do not overlap."""
    return a[1] < b[0] or b[1] < a[0]


def range_record(value: Any) -> Optional[dict[str, Any]]:
    """The band a headcount statement gave, or None when it gave one number."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    bounds = range_bounds(value)
    if bounds is None or bounds[0] == bounds[1]:
        return None
    return {"min": int(bounds[0]), "max": None if bounds[1] == float("inf") else int(bounds[1]),
            "text": str(value).strip()[:80]}
