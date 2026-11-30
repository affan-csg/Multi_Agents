"""Canonical value normalization shared by research and persistence.

Lives in its own module so ``discovery.research`` (writer) and ``db`` (reader
of historical rows) can share one definition without importing each other.

The only taxonomy normalized today is ``company_type``. Google's grounded
search returns the same ownership type under many wordings ("Public Company",
"publicly traded company", "small business", "SME", ...). Storing those raw
forked the ICP classification: an exact-match lookup on ``smb`` never saw
"small business", so a correctly researched company still scored as
unclassified. The canonical set matches icp.yaml's enabled practice/company
categories.

A wording outside the alias table is *not* discarded: it is slugged and
returned as-is, because inventing a nearest category would be a guess and
dropping it would lose researched evidence.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# Canonical company types the ICP classifier and the dashboard already use.
STARTUP = "startup"
SMB = "smb"
SYSTEM_INTEGRATOR = "system_integrator"
PUBLIC_COMPANY = "public_company"
PRIVATE_COMPANY = "private_company"

CANONICAL_COMPANY_TYPES = frozenset({
    STARTUP, SMB, SYSTEM_INTEGRATOR, PUBLIC_COMPANY, PRIVATE_COMPANY,
})

# Every alias is compared after lowercasing, stripping punctuation around a
# token, and collapsing internal separators to single spaces. Aliases are
# matched exactly (never by substring) so a claim such as "not a public
# company" cannot be read as "public company".
_COMPANY_TYPE_ALIASES: dict[str, str] = {
    # startup
    "startup": STARTUP,
    "start up": STARTUP,
    "startups": STARTUP,
    "start up company": STARTUP,
    "early stage": STARTUP,
    "early stage company": STARTUP,
    "early stage startup": STARTUP,
    "seed stage": STARTUP,
    "seed stage company": STARTUP,
    "venture backed startup": STARTUP,
    # smb
    "smb": SMB,
    "smbs": SMB,
    "sme": SMB,
    "smes": SMB,
    "small business": SMB,
    "small businesses": SMB,
    "small company": SMB,
    "small and medium business": SMB,
    "small and medium sized business": SMB,
    "small to medium business": SMB,
    "small to medium sized business": SMB,
    "small or medium business": SMB,
    "small and midsize business": SMB,
    "small to midsize business": SMB,
    "mid market": SMB,
    "midmarket": SMB,
    "mid market company": SMB,
    "mid sized company": SMB,
    "midsize company": SMB,
    # system integrator
    "system integrator": SYSTEM_INTEGRATOR,
    "system integrators": SYSTEM_INTEGRATOR,
    "systems integrator": SYSTEM_INTEGRATOR,
    "systems integrators": SYSTEM_INTEGRATOR,
    "system integration": SYSTEM_INTEGRATOR,
    "systems integration": SYSTEM_INTEGRATOR,
    "system integration company": SYSTEM_INTEGRATOR,
    "it integrator": SYSTEM_INTEGRATOR,
    "it systems integrator": SYSTEM_INTEGRATOR,
    "si": SYSTEM_INTEGRATOR,
    # public company
    "public company": PUBLIC_COMPANY,
    "public companies": PUBLIC_COMPANY,
    "publicly traded": PUBLIC_COMPANY,
    "publicly traded company": PUBLIC_COMPANY,
    "publicly traded corporation": PUBLIC_COMPANY,
    "public corporation": PUBLIC_COMPANY,
    "listed company": PUBLIC_COMPANY,
    "publicly listed company": PUBLIC_COMPANY,
    # private company
    "private company": PRIVATE_COMPANY,
    "private companies": PRIVATE_COMPANY,
    "privately held": PRIVATE_COMPANY,
    "privately held company": PRIVATE_COMPANY,
    "privately owned company": PRIVATE_COMPANY,
    "private corporation": PRIVATE_COMPANY,
    "private limited company": PRIVATE_COMPANY,
    "independent company": PRIVATE_COMPANY,
}

_NON_ALIAS_CHARS = re.compile(r"[^a-z0-9]+")


def _alias_form(text: str) -> str:
    """Lowercase, separator-normalized form used to look aliases up."""
    collapsed = _NON_ALIAS_CHARS.sub(" ", text.strip().lower())
    return " ".join(collapsed.split())


def company_type_slug(text: str) -> str:
    """The legacy flattening (``Public Company`` -> ``public_company``)."""
    return "_".join(_alias_form(text).split())


def normalize_company_type(value: Any) -> Optional[str]:
    """Canonical company type for a researched wording, or ``None``.

    ``None``/blank input returns ``None``. A canonical value passes through
    unchanged, an alias resolves to its canonical value, and an unknown
    wording is returned slugged so no researched evidence is dropped.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    alias = _alias_form(text)
    if not alias:
        return None
    canonical = _COMPANY_TYPE_ALIASES.get(alias)
    if canonical is not None:
        return canonical
    slug = "_".join(alias.split())
    return slug or None


def normalize_company_type_row(value: Any) -> Any:
    """Normalize a stored ``company_type`` envelope read back from the database.

    Rows written before write-time canonicalization still hold wordings like
    ``small business``. Normalizing on read makes those rows score correctly
    without a data migration, and leaves every other envelope field (source,
    URL, confidence, timestamp) untouched.
    """
    if not isinstance(value, dict):
        return value
    stored = value.get("value")
    if isinstance(stored, str):
        canonical = normalize_company_type(stored)
        if canonical and canonical != stored:
            return {**value, "value": canonical}
    return value
