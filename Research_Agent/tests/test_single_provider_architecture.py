"""Regression lock for the single-Gemini-key, single-AI-provider architecture.

CSG Research Agent uses exactly one AI provider (Gemini) and exactly one
GEMINI_API_KEY -- no Groq/Tavily fallback, no multi-key rotation. These
tests guard against reintroducing either.
"""

from __future__ import annotations

import importlib

import pytest


def test_groq_tavily_module_is_removed():
    """The groq_tavily discovery provider module must not exist."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("csg.discovery.groq_tavily")


def test_groq_tavily_provider_not_exported():
    from csg import discovery

    assert not hasattr(discovery, "GroqTavilyProvider")
    assert "GroqTavilyProvider" not in discovery.__all__


def test_enrich_via_groq_tavily_function_is_removed():
    """The legacy Tavily/Groq enrichment fallback function must not exist on
    the research module -- there is nothing left to fall back to."""
    from csg.discovery import research

    assert not hasattr(research, "_enrich_via_groq_tavily")


def test_usage_providers_list_has_no_groq_or_tavily():
    """Settings > Usage must only track providers that can actually produce
    api_usage rows: gemini, hunter and the two search providers."""
    from csg import api

    assert api._USAGE_PROVIDERS == ("gemini", "hunter", "exa", "serper")


def test_gemini_key_pool_reads_only_the_single_env_var(monkeypatch):
    """GEMINI_API_KEY_2/_3/etc. must never be read -- single-key architecture."""
    from csg.discovery.gemini_keys import GeminiKeyPool

    monkeypatch.setenv("GEMINI_API_KEY", "the-one-key")
    monkeypatch.setenv("GEMINI_API_KEY_2", "should-be-ignored")
    monkeypatch.setenv("GEMINI_API_KEY_99", "also-ignored")

    pool = GeminiKeyPool.from_env()

    assert pool.keys == ["the-one-key"]
    assert len(pool) == 1


def test_qualify_backend_has_no_groq_or_tavily_import():
    """The qualification module must not reference the removed providers."""
    import inspect

    from csg import qualify

    source = inspect.getsource(qualify)
    assert "groq" not in source.lower()
    assert "tavily" not in source.lower()
