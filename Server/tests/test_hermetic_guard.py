"""The permanent guard in tests/conftest.py: no Server test can reach live Gemini.

Nothing here makes a request: the guard raises before any client exists, and the "mock still works" tests use
fakes. They exist so that someone weakening the guard breaks a test instead of quietly spending quota.
"""

from __future__ import annotations

import os

import pytest

from outreach import llm
from outreach.config import load_config
from outreach.models import ImportedProspect
from outreach.personalize import draft_message

GUARD = "LIVE GEMINI CALL BLOCKED"


def test_no_provider_key_survives_into_a_test_even_though_the_agents_load_dotenv():
    # Importing outreach.config (done above) ran load_dotenv on a developer's real .env; nothing may remain.
    import outreach.config  # noqa: F401
    import csg.config  # noqa: F401

    leaked = [n for n in os.environ if n.startswith("GEMINI_API_KEY") and os.environ[n]]
    assert leaked == []
    for name in ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "TAVILY_API_KEY", "HUNTER_API_KEY"):
        assert not os.environ.get(name), name


def test_an_unstubbed_outreach_draft_makes_no_call_at_all():
    prospect = ImportedProspect(research_domain="acme.com", name="Acme", industry="SaaS", contact_name="Dana",
                                raw_prospect={"field_support": {"industry": True}})
    draft = draft_message(load_config(), prospect)           # no key -> no_key, no client is ever built
    assert draft.personalized_from == "template_only" and draft.failure.code == "no_key"


def test_a_stray_key_plus_an_unstubbed_client_fails_the_test_loudly(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "a-key-set-by-a-careless-test")
    with pytest.raises(pytest.fail.Exception, match=GUARD):
        llm.generate("hello")                                 # not swallowed into an `error` result
    prospect = ImportedProspect(research_domain="acme.com", name="Acme", industry="SaaS", contact_name="Dana",
                                raw_prospect={"field_support": {"industry": True}})
    with pytest.raises(pytest.fail.Exception, match=GUARD):
        draft_message(load_config(), prospect)


def test_the_sdk_client_itself_is_blocked_too():
    from google import genai
    from google.genai import client as genai_client

    for factory in (genai.Client, genai_client.Client):
        with pytest.raises(pytest.fail.Exception, match=GUARD):
            factory(enterprise=True, api_key="x")


def test_research_s_factory_is_blocked_through_the_same_sdk_guard():
    from csg.discovery.gemini_keys import make_gemini_client

    with pytest.raises(pytest.fail.Exception, match=GUARD):
        make_gemini_client("a-key")


def test_an_explicit_mock_is_allowed(monkeypatch):
    class Reply:
        text = "SUBJECT: Hi\n\nBODY: A real body."

    class Fake:
        models = None

        def __init__(self):
            self.models = self

        def generate_content(self, **kwargs):
            return Reply()

    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setattr(llm, "make_gemini_client", lambda key: Fake())
    assert llm.generate("hello").text.startswith("SUBJECT")


def test_an_offline_sdk_test_can_substitute_the_sdk_client(monkeypatch):
    seen = {}

    class FakeSdkClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr("google.genai.Client", FakeSdkClient)
    llm.make_gemini_client.real_make_gemini_client("offline-fake")
    assert seen == {"enterprise": True, "api_key": "offline-fake"}
