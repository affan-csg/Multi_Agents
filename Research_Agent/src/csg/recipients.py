"""Which stored contacts can be written to at all.

A company with no usable address is kept in the research results with its score, tier and run
associations and goes on to Outreach like any other selected company; there it waits in Manual Review as
"Contact needed" until a contact is found or a person types one in (``handoff.decide`` notes it, never holds).

Usable means an address of a plausible shape that the provider has not called dead. Whether it is
*verified* is a separate question that Outreach answers: anything short of ``valid`` waits there for a
person's approval (``outreach/recipients.py``).
"""

from __future__ import annotations

import re
from typing import Any, Iterable

UNUSABLE_VERIFICATIONS = frozenset({"invalid", "disposable"})
_ADDRESS = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def usable(contact: dict[str, Any]) -> bool:
    email = contact.get("email")
    if not isinstance(email, str) or not _ADDRESS.match(email.strip()):
        return False
    return str(contact.get("verification") or "").strip().lower() not in UNUSABLE_VERIFICATIONS


def has_usable(contacts: Iterable[dict[str, Any]]) -> bool:
    return any(usable(c) for c in contacts)
