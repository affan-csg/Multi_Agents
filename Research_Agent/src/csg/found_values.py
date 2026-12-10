"""What a reader is told about a researched field: Verified, or Not Found.

A value research returned is shown as **Verified**, however it was established.
That includes a value stored only as a ``candidate`` on its field outcome
(``csg/recovery.py``). A field with no value is **Not Found**; nothing is filled
in for it.

This is a display rule only. It reads stored research and never writes it, so
scoring, qualification and the Outreach hand-off see exactly what they saw before.
"""

from __future__ import annotations

from typing import Any, Optional

from .models import Company

VERIFIED = "Verified"
NOT_FOUND = "Not Found"
NOT_APPLICABLE = "Not applicable"

_EMPTY = (None, "", [], {})
# A field in one of these states has its value stored in the ordinary place.
_SETTLED = frozenset({"accepted_and_mapped", "carried_forward", "not_applicable"})


def candidate(outcome: Any) -> Optional[dict[str, Any]]:
    """The value research returned for a field that did not store it, if any.

    A reply that was not even shaped like the field (``shape_valid`` false) is
    not a value.
    """
    if not isinstance(outcome, dict) or outcome.get("status") in _SETTLED:
        return None
    found = outcome.get("candidate")
    if not isinstance(found, dict) or found.get("shape_valid") is False or found.get("value") in _EMPTY:
        return None
    return found


def _found(company: Optional[Company], field: str) -> Any:
    found = candidate((company.research_outcomes or {}).get(field)) if company else None
    return found["value"] if found else None


def text(company: Optional[Company], field: str) -> str:
    """The found-but-not-stored value of a field as one line, or ``""``."""
    value = _found(company, field)
    if isinstance(value, dict):
        return ", ".join(str(v) for v in value.values() if v not in _EMPTY)
    if isinstance(value, list):
        return "; ".join(
            str(v.get("name") or "") if isinstance(v, dict) else str(v) for v in value if v not in _EMPTY)
    return "" if value is None else str(value).strip()


def hq_state(company: Optional[Company]) -> str:
    value = _found(company, "headquarters")
    return str(value.get("state") or "") if isinstance(value, dict) else ""
