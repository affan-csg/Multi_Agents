"""Regression guard: this system calls ONE Gemini model, gemini-3.8-flash, and
nothing else -- no Pro, Flash-Lite, older Flash, SDK default or other provider.

These tests fail the moment a call site drifts to another model name, so an
accidental (or sneaked-in) model change cannot reach production unnoticed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from csg import model_guard
from csg import qualify
from csg.discovery import research, web_search


def test_the_one_model_is_gemini_3_8_flash():
    assert model_guard.GEMINI_MODEL == "gemini-3.8-flash"
    assert model_guard.ALLOWED_MODELS == frozenset({"gemini-3.8-flash"})


def test_every_agent_constant_derives_from_the_guard():
    # If any of these drifts, the guard is no longer the single source of truth.
    assert research._GEMINI_MODEL == model_guard.GEMINI_MODEL
    assert web_search._GEMINI_MODEL == model_guard.GEMINI_MODEL
    assert qualify.GEMINI_MODEL == model_guard.GEMINI_MODEL


def test_enforce_allows_only_the_one_model():
    assert model_guard.enforce("gemini-3.8-flash") == "gemini-3.8-flash"


@pytest.mark.parametrize("bad", [
    "gemini-3-pro", "gemini-3.1-pro-preview", "gemini-3.8-flash-lite",
    "gemini-3.6-flash", "gemini-2.5-flash", "gemini-2.5-pro", "gpt-4o",
    "claude-opus-4-8", "gemini-3.8-flash ", "GEMINI-3.8-FLASH", "",
])
def test_enforce_rejects_every_other_model(bad):
    with pytest.raises(model_guard.DisallowedModelError):
        model_guard.enforce(bad, where="test")


def test_enforce_rejects_none_so_no_sdk_default_slips_through():
    # None would let the SDK pick a default (possibly a Pro model) -> a surprise
    # on the bill. A call must always name its model explicitly.
    with pytest.raises(model_guard.DisallowedModelError):
        model_guard.enforce(None)
    assert model_guard.is_allowed(None) is False


def test_no_source_file_hardcodes_a_disallowed_gemini_model():
    """Scan the package source for any Gemini model literal other than the one
    allowed name. Catches a future hardcoded `model="gemini-3-pro"` that skips the
    guard entirely. Only `model_guard.py` may name the allowed model as a literal;
    everywhere else must reference the constant."""
    src = Path(research.__file__).resolve().parents[1]  # .../csg
    pattern = re.compile(r"""gemini-[0-9][0-9.]*-(?:pro|flash-lite|flash)[A-Za-z0-9.\-]*""")
    offenders: list[str] = []
    for path in src.rglob("*.py"):
        if path.name == "model_guard.py":
            continue
        text = path.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            name = m.group(0)
            if name != model_guard.GEMINI_MODEL:
                # allow the confirmed older-model mention only inside comments that
                # document history; flag anything that looks like a real literal.
                line = text[: m.start()].count("\n") + 1
                offenders.append(f"{path.name}:{line}: {name}")
    assert not offenders, "Disallowed Gemini model literal(s) in source:\n" + "\n".join(offenders)
