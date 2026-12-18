"""Personalization must never block a send on missing research data or a
missing LLM key -- falls back to a generic template deterministically, but
only as a true last resort. See personalize.py's module docstring for the
tiers this exercises: pain_summary/recommended_angle (qualify output) ->
other cached research data (industry/description/open_reqs/score
explanation) via a plain LLM call -> static template_only (with the reason
in DraftedMessage.failure). There is no web-search tier."""

from __future__ import annotations

import os

import pytest

from outreach.config import load_config
from outreach.models import ImportedProspect
from outreach.personalize import DraftedMessage, _render_open_reqs, draft_message


def test_falls_back_to_template_when_truly_no_research_data():
    """No pain_summary/recommended_angle AND no industry/description/open_reqs/
    score explanation -- nothing at all for an LLM to personalize from, and no
    LLM key configured anyway, so the static template is the honest result."""
    cfg = load_config()
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", contact_name="Jane",
        contact_email="jane@acme.com",
    )
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "template_only"
    assert "Acme" in draft.body
    assert draft.subject


def test_falls_back_to_template_when_no_llm_key_even_with_pain_summary():
    cfg = load_config()
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", contact_name="Jane",
        pain_summary="hiring urgently for ML roles",
        recommended_angle="lead with nearshore delivery speed",
    )
    draft = draft_message(cfg, prospect)
    # No GEMINI_API_KEY (the conftest guard clears it) -> llm.generate answers `no_key` without building a
    # client, so this must not raise and must still produce a usable draft. With the model unavailable, even
    # the research-data tier is skipped (the same failure would repeat), so this lands on the static template
    # -- and says why.
    assert draft.personalized_from == "template_only"
    assert draft.body
    assert draft.failure is not None and draft.failure.code == "no_key"


def test_uses_llm_on_research_data_when_qualification_missing(monkeypatch):
    """The regression this whole change fixes: an A/B-tier company with real
    research (industry, description, open reqs) but no pain_summary/
    recommended_angle yet (qualify hasn't run/finished) must still get a
    genuinely personalized, LLM-drafted email -- not fall straight to the
    generic template and land in needs_review."""
    cfg = load_config()
    prospect = ImportedProspect(
        research_domain="revivn.com", name="Revivn", tier="A", score=72,
        contact_name="Katie", contact_email="katie@revivn.com",
        industry="IT Asset Management",
        description="Revivn refurbishes and resells enterprise IT equipment.",
        open_reqs=[{"title": "Recruiter", "location": "Remote"}],
    )
    monkeypatch.setattr(
        "outreach.personalize._call_llm",
        lambda prompt: "SUBJECT: Scaling your recruiting\n\nBODY: Hi Katie, ... Best, Sig",
    )
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "research_data"
    assert draft.subject == "Scaling your recruiting"


def test_falls_back_to_template_when_research_data_llm_call_fails(monkeypatch):
    """Research data is present, but every LLM call fails (network error,
    unparseable response, etc.) -- must still degrade to the static template
    rather than raising or leaving the item without a draft at all."""
    cfg = load_config()
    prospect = ImportedProspect(
        research_domain="revivn.com", name="Revivn", contact_name="Katie",
        industry="IT Asset Management",
    )
    monkeypatch.setattr("outreach.personalize._call_llm", lambda prompt: None)
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "template_only"
    assert draft.body


def test_research_data_path_not_used_when_pain_summary_already_succeeds(monkeypatch):
    """When qualify data IS present and the LLM call succeeds, the research-
    data prompt must never even be tried -- pain_summary/recommended_angle is
    the richer, preferred source."""
    cfg = load_config()
    cfg.personalization["quality"] = {"repair_attempts": 0}      # this is about WHICH prompt tier runs, not retries
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", contact_name="Jane",
        pain_summary="hiring urgently for ML roles",
        industry="Software",
    )
    calls = []

    def fake_call_llm(prompt):
        calls.append(prompt)
        return (
            "SUBJECT: Software hiring at Acme\n\nBODY: Hi Jane,\n\nAcme is a software company, and hiring for engineering "
            "roles is the kind of work that usually outruns a small recruiting team. CSG is a US talent "
            "delivery firm specialised in technology and AI hiring. Would it be worth a short conversation about how "
            "you are covering that hiring right now?\n\nBest,\nAffan Jan\nCareer Source Group LLC\nAlpharetta, "
            "Georgia\nhttps://careersourcegroup.com/"
        )

    monkeypatch.setattr("outreach.personalize._call_llm", fake_call_llm)
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "pain_summary"
    assert len(calls) == 1  # only the qualify-data prompt was ever rendered/called


def test_there_is_no_web_search_tier():
    """The web-search redraft tier (Gemini grounding, Groq+Tavily, Anthropic web_search) was removed: a draft is
    written only from what Research cached. The parameter is gone, and nothing is ever stored as 'web_search'."""
    import inspect

    import outreach.personalize as personalize

    assert "use_web_search" not in inspect.signature(draft_message).parameters
    with pytest.raises(TypeError):
        draft_message(load_config(), ImportedProspect(research_domain="g.com"), use_web_search=True)  # type: ignore[call-arg]
    for gone in ("_call_llm_with_search", "_call_gemini_with_search", "_call_anthropic", "_call_groq_plain",
                 "_call_groq_with_tavily", "_tavily_search", "_render_web_search_prompt"):
        assert not hasattr(personalize, gone), gone


def test_nothing_cached_means_template_and_no_model_call(monkeypatch):
    """A prospect with no research at all is never sent to a model (nothing to ground an email in) and says why."""
    cfg = load_config()
    prospect = ImportedProspect(research_domain="ghost.com", name="Ghost", contact_name="Sam")
    monkeypatch.setattr("outreach.personalize._call_llm",
                        lambda prompt: pytest.fail("no research data -> the model must not be asked"))
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "template_only"
    assert draft.failure is not None and draft.failure.code == "no_research_data"


def test_llm_draft_has_no_failure(monkeypatch):
    cfg = load_config()
    prospect = ImportedProspect(research_domain="revivn.com", name="Revivn", contact_name="Katie",
                                industry="IT Asset Management")
    monkeypatch.setattr("outreach.personalize._call_llm", lambda prompt: "SUBJECT: Hi\n\nBODY: body text")
    draft = draft_message(cfg, prospect)
    assert draft.personalized_from == "research_data"
    assert draft.failure is None


# --- hiring-signal wording (open_reqs placeholder) --------------------------
# Regression cover: an empty open_reqs list must never be rendered into a
# prompt as flatly "(no open roles listed)" when hiring_signal is "unknown"
# -- that phrasing reads as "confirmed not hiring" to an LLM, which is not
# what "we never found their careers site/ATS" means. See
# Research_Agent's models.HiringSignal / scoring.py's module docstring for
# the same distinction enforced upstream.

def test_render_open_reqs_confirmed_empty_says_no_roles_listed():
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", hiring_signal="confirmed", open_reqs=[],
    )
    assert _render_open_reqs(prospect, 3) == "- (no open roles listed)"


def test_render_open_reqs_unknown_signal_does_not_claim_no_roles():
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", hiring_signal="unknown", open_reqs=[],
    )
    rendered = _render_open_reqs(prospect, 3)
    assert "no open roles listed" not in rendered
    assert "not assume" in rendered or "unavailable" in rendered


def test_render_open_reqs_missing_signal_defaults_to_confirmed_wording():
    """No hiring_signal at all (e.g. the synthetic test-campaign fixtures, or
    a prospect imported before this field existed) must not be treated as
    'unknown' by default -- only an explicit 'unknown' changes the wording."""
    prospect = ImportedProspect(research_domain="acme.com", name="Acme", open_reqs=[])
    assert _render_open_reqs(prospect, 3) == "- (no open roles listed)"


def test_render_open_reqs_lists_real_reqs_regardless_of_signal():
    prospect = ImportedProspect(
        research_domain="acme.com", name="Acme", hiring_signal="unknown",
        open_reqs=[{"title": "Backend Engineer", "location": "Remote"}],
    )
    rendered = _render_open_reqs(prospect, 3)
    assert rendered == "- Backend Engineer (Remote)"
