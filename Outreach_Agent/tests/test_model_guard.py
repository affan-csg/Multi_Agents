"""Regression guard: Outreach and the Conversation Agent call ONE Gemini model,
gemini-3.8-flash, and nothing else. Mirrors Research's test_model_guard.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from outreach import model_guard, llm


def test_the_one_model_is_gemini_3_8_flash():
    assert model_guard.GEMINI_MODEL == "gemini-3.8-flash"
    assert model_guard.ALLOWED_MODELS == frozenset({"gemini-3.8-flash"})


def test_llm_constant_derives_from_the_guard():
    assert llm.GEMINI_MODEL == model_guard.GEMINI_MODEL


@pytest.mark.parametrize("bad", [
    "gemini-3-pro", "gemini-3.1-pro-preview", "gemini-3.8-flash-lite",
    "gemini-3.6-flash", "gemini-2.5-flash", "gpt-4o", None, "",
])
def test_enforce_rejects_every_other_model(bad):
    with pytest.raises(model_guard.DisallowedModelError):
        model_guard.enforce(bad, where="test")


def test_enforce_allows_the_one_model():
    assert model_guard.enforce("gemini-3.8-flash") == "gemini-3.8-flash"


def test_no_source_file_hardcodes_a_disallowed_gemini_model():
    src = Path(llm.__file__).resolve().parent  # .../outreach
    pattern = re.compile(r"""gemini-[0-9][0-9.]*-(?:pro|flash-lite|flash)[A-Za-z0-9.\-]*""")
    offenders: list[str] = []
    for path in src.rglob("*.py"):
        if path.name == "model_guard.py":
            continue
        text = path.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            if m.group(0) != model_guard.GEMINI_MODEL:
                line = text[: m.start()].count("\n") + 1
                offenders.append(f"{path.name}:{line}: {m.group(0)}")
    assert not offenders, "Disallowed Gemini model literal(s):\n" + "\n".join(offenders)
