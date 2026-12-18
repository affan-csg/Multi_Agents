"""Test setup for Server: puts Server/ on sys.path so `import app` resolves
the same way it does when uvicorn runs `app:app` from that directory, and
makes the two agent packages importable (installed editable, same as the
CI job / local venv)."""

from __future__ import annotations

import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))


# --- hermetic provider guard (permanent) ----------------------------------------------------------------
#
# The Server tests import both agents, and each agent's config module loads its own `.env` (a developer's real
# one) when it is imported -- including a real GEMINI_API_KEY. Without a guard, a test that reaches drafting,
# qualification or discovery could make a LIVE Gemini request and spend quota. So:
#
#   1. Before anything imports the agents (this file is loaded first), every provider variable is set to an
#      EMPTY value. python-dotenv does not override a variable that is already set, and Server/app.py's
#      `_set_default` only fills variables that are absent, so a real key from any `.env` can never enter the
#      process.
#   2. For every test (autouse), the variables are removed and building a Gemini client -- the Outreach
#      factory `outreach.llm.make_gemini_client` or the SDK's own `google.genai.Client` -- fails the test LOUDLY
#      (`pytest.fail`, a BaseException, so no `except Exception` in the code under test can swallow it and
#      turn it into a quiet "error"). A test that needs a client patches one of those itself (a fake, or the
#      SDK's transport); its patch is applied after this one and wins. Retry pauses become no-ops.
#
# Hunter is blanked for the same reason: no Server test may spend a contact-search credit.
import os

import pytest

PROVIDER_ENV = (
    "GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "ANTHROPIC_API_KEY", "GROQ_API_KEY",
    "TAVILY_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "HUNTER_API_KEY",
)
for _name in PROVIDER_ENV:
    os.environ[_name] = ""


def live_gemini_blocked(*_args, **_kwargs):
    pytest.fail(
        "LIVE GEMINI CALL BLOCKED: a Server test tried to build a real Gemini client. Patch "
        "outreach.llm.make_gemini_client (or google.genai.Client) with a fake in the test that needs it.",
        pytrace=False,
    )


@pytest.fixture(autouse=True)
def _hermetic_providers(monkeypatch):
    # Blank, never delete: an absent variable would let a first-time `import csg.config` /
    # `import outreach.config` inside a test run load_dotenv and pull a developer's real key back in.
    for name in list(os.environ):
        if name.startswith("GEMINI_API_KEY") or name in PROVIDER_ENV:
            monkeypatch.setenv(name, "")
    for name in PROVIDER_ENV:
        monkeypatch.setenv(name, "")

    from google import genai
    from outreach import llm

    live_gemini_blocked.real_make_gemini_client = llm.make_gemini_client
    monkeypatch.setattr(llm, "make_gemini_client", live_gemini_blocked)
    monkeypatch.setattr(llm, "_sleep", lambda seconds: None)
    monkeypatch.setattr(genai, "Client", live_gemini_blocked)
    try:
        import google.genai.client as genai_client
        monkeypatch.setattr(genai_client, "Client", live_gemini_blocked)
    except ImportError:  # pragma: no cover
        pass
