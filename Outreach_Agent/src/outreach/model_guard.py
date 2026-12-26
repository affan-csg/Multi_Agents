"""The single source of truth for which Gemini model this system may call.

Every Gemini call across Research, Outreach and the Conversation Agent must use
``GEMINI_MODEL`` and nothing else -- no Pro, no Flash-Lite, no older Flash, no
SDK default, no environment override, no alternative provider. This module is the
one place that name is defined; every agent's own model constant is derived from
it (``_GEMINI_MODEL = model_guard.GEMINI_MODEL``), and ``enforce`` is the guard
that turns an accidental other-model call into an immediate, loud failure instead
of a silent bill.

It is byte-identical in the Research and Outreach agents (a parity test in
``Server/`` keeps them in step), so neither imports the other.

Why a guard and not just a constant: a constant prevents a typo at the call
sites that use it, but not a future call that hardcodes another name or reads a
model from config/env. ``enforce`` is cheap to call at each generate site and
makes "only gemini-3.8-flash, ever" a tested invariant rather than a convention.
"""

from __future__ import annotations

from typing import Optional

# The ONLY model this system may call. Changing it is a deliberate, reviewed act.
GEMINI_MODEL = "gemini-3.8-flash"

# The allow-list is intentionally a single entry. It is a set (not just the bare
# constant) so a future, explicitly-approved second model is a one-line, visible
# change here -- never an accident at a call site.
ALLOWED_MODELS = frozenset({GEMINI_MODEL})


class DisallowedModelError(ValueError):
    """Raised when a Gemini call names a model outside ALLOWED_MODELS."""


def is_allowed(model: Optional[str]) -> bool:
    """True only for an exact allow-listed model name. ``None`` is NOT allowed:
    a call must name its model explicitly rather than fall back to an SDK default
    (which could be a Pro model and a surprise on the bill)."""
    return isinstance(model, str) and model in ALLOWED_MODELS


def enforce(model: Optional[str], *, where: str = "") -> str:
    """Return ``model`` if it is allow-listed, else raise ``DisallowedModelError``.
    Call this right before a ``generate_content`` so an unintended model never
    reaches the API. ``where`` names the call site for the error message."""
    if is_allowed(model):
        return model  # type: ignore[return-value]
    site = f" at {where}" if where else ""
    raise DisallowedModelError(
        f"Gemini call{site} used model {model!r}; only {sorted(ALLOWED_MODELS)} "
        f"is permitted. This system calls one model on purpose -- see "
        f"model_guard.GEMINI_MODEL."
    )
