"""Gemini single-key management -- pure logic, no network and no real keys.

All AI operations use one GEMINI_API_KEY. Quota exhaustion is handled by the
shared Gemini queue (pause/resume), not by key rotation. See
src/csg/discovery/gemini_keys.py.
"""

from __future__ import annotations

import asyncio

import pytest

from csg.discovery.gemini_keys import (
    GeminiKeyPool,
    is_daily_quota_exhausted,
    make_gemini_client,
)


def test_client_uses_agent_platform_express_mode(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("google.genai.Client", FakeClient)
    make_gemini_client("test-key")

    assert captured["enterprise"] is True
    assert captured["api_key"] == "test-key"
    options = captured["http_options"]
    assert options.httpx_client.timeout.connect == 10.0
    assert options.httpx_client.timeout.read == 30.0
    assert options.httpx_async_client.timeout.connect == 10.0
    assert options.httpx_async_client.timeout.read == 30.0
    options.httpx_client.close()
    asyncio.run(options.httpx_async_client.aclose())


class _FakeError(Exception):
    """Stands in for google.genai.errors.APIError / the raw ClientError this
    SDK actually raises -- both expose message text; the real APIError also
    exposes .code/.details, which some tests attach directly."""


def _daily_quota_error() -> Exception:
    # The exact shape observed live: a plain ClientError whose message embeds
    # the JSON body, with no structured .details attribute.
    return _FakeError(
        "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': "
        "'You exceeded your current quota, please check your plan and "
        "billing details.', 'status': 'RESOURCE_EXHAUSTED'}}"
    )


def _structured_daily_quota_error() -> Exception:
    exc = _FakeError("429 quota")
    exc.code = 429
    exc.details = {
        "error": {"details": [{"violations": [{"quotaId": "GenerateContentPerDayPerProjectPerModel"}]}]}
    }
    return exc


def _structured_per_minute_error() -> Exception:
    exc = _FakeError("429 rate limit")
    exc.code = 429
    exc.details = {
        "error": {"details": [{"violations": [{"quotaId": "GenerateContentPerMinutePerProjectPerModel"}]}]}
    }
    return exc


def _live_daily_quota_error() -> Exception:
    """The exact shape google.genai.errors.APIError.details takes for a real
    daily-quota 429: no QuotaFailure/violations block at all, just a generic
    rpc.Help link. Captured from a live failed run -- see the bug this
    guards: is_daily_quota_exhausted() used to read an empty-but-truthy
    error.details list as "structured details present, no PerDay violation,
    therefore per-minute" and refuse to rotate keys, so a real daily-quota
    error never triggered failover."""
    exc = _FakeError("429 RESOURCE_EXHAUSTED. ...")
    exc.code = 429
    exc.details = {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota, please check your "
                       "plan and billing details.",
            "status": "RESOURCE_EXHAUSTED",
            "details": [{
                "@type": "type.googleapis.com/google.rpc.Help",
                "links": [{"description": "Learn more about Gemini API quotas",
                          "url": "https://ai.google.dev/gemini-api/docs/rate-limits"}],
            }],
        }
    }
    return exc


def _network_error() -> Exception:
    return _FakeError("ConnectError: [SSL: UNEXPECTED_EOF_WHILE_READING]")


def _server_error() -> Exception:
    exc = _FakeError("500 internal error")
    exc.code = 500
    return exc


# --- is_daily_quota_exhausted ---------------------------------------------

def test_recognizes_the_live_error_shape():
    """The exact ClientError text this SDK raised in a real quota-exhausted run."""
    assert is_daily_quota_exhausted(_daily_quota_error())


def test_recognizes_structured_per_day_violation():
    assert is_daily_quota_exhausted(_structured_daily_quota_error())


def test_does_not_flag_structured_per_minute_violation():
    """A per-minute cap recovers in seconds -- must not burn through the key
    pool for something the caller's own backoff already handles."""
    assert not is_daily_quota_exhausted(_structured_per_minute_error())


def test_recognizes_live_daily_quota_error_with_no_violations_block():
    """Regression: a real 429 whose error.details is just a generic
    rpc.Help link (no QuotaFailure/violations) was misread as "structured
    details present, no PerDay violation -> must be per-minute" and never
    rotated to the next key. This is the actual shape Gemini returned in a
    live quota-exhausted discovery run."""
    assert is_daily_quota_exhausted(_live_daily_quota_error())


def test_does_not_flag_network_errors():
    assert not is_daily_quota_exhausted(_network_error())


def test_does_not_flag_server_errors():
    assert not is_daily_quota_exhausted(_server_error())


# --- GeminiKeyPool ----------------------------------------------------------

def test_from_env_reads_single_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "only-key")
    pool = GeminiKeyPool.from_env()
    assert pool.keys == ["only-key"]


def test_from_env_ignores_numbered_keys(monkeypatch):
    """Single-key architecture: GEMINI_API_KEY_2/_3 are not read at all."""
    monkeypatch.setenv("GEMINI_API_KEY", "key-one")
    monkeypatch.setenv("GEMINI_API_KEY_2", "key-two")
    monkeypatch.setenv("GEMINI_API_KEY_3", "key-three")
    pool = GeminiKeyPool.from_env()
    assert pool.keys == ["key-one"]


def test_from_env_empty_when_unset(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    pool = GeminiKeyPool.from_env()
    assert not pool
    assert len(pool) == 0


def test_attempts_yields_single_key():
    pool = GeminiKeyPool(keys=["a"])
    attempts = list(pool.attempts())
    assert [a.key for a in attempts] == ["a"]
    assert [a.index for a in attempts] == [1]
    assert all(a.total == 1 for a in attempts)


def test_mark_exhausted_skips_key_on_next_attempts_call():
    """A key marked exhausted mid-run is skipped on a subsequent attempt
    (e.g. the next prompt in the same job)."""
    pool = GeminiKeyPool(keys=["a"])
    first_pass = list(pool.attempts())
    assert [a.key for a in first_pass] == ["a"]

    pool.mark_exhausted("a")
    second_pass = list(pool.attempts())
    assert second_pass == []


def test_should_advance_always_false():
    """Single-key architecture: there is never a second key to advance to.
    Daily quota exhaustion is handled by the shared Gemini queue pausing
    jobs until quota resets, not by key rotation."""
    pool = GeminiKeyPool(keys=["a"])
    assert not pool.should_advance(_daily_quota_error())
    assert not pool.should_advance(_network_error())
    assert not pool.should_advance(_server_error())


def test_exhausted_message_mentions_quota_reset():
    pool = GeminiKeyPool(keys=["a"])
    msg = pool.exhausted_message()
    assert "quota" in msg.lower()
    assert "GEMINI_API_KEY_2" not in msg  # no multi-key guidance


def test_exhausted_message_when_no_keys_configured():
    pool = GeminiKeyPool(keys=[])
    msg = pool.exhausted_message()
    assert "not set" in msg.lower()


# --- connection-error classification (gemini_keys.py, shared) --------------

def test_network_errors_are_distinguished_from_quota_errors():
    """A TLS handshake drop is not a quota problem -- it should retry the
    same key, not rotate to a different one. Shared by web_search.py,
    research.py, and qualify.py so the classification can't drift between
    them."""
    import httpx
    from csg.discovery.gemini_keys import is_connection_error

    assert is_connection_error(httpx.ConnectError("SSL EOF"))
    assert is_connection_error(httpx.ConnectTimeout("timed out"))
    assert is_connection_error(httpx.ReadTimeout("timed out"))
    assert is_connection_error(httpx.RemoteProtocolError("reset"))
    assert not is_connection_error(_daily_quota_error())
    assert not is_connection_error(ValueError("not a network error"))


def test_ssl_eof_message_without_httpx_type_is_still_a_connection_error():
    """The google-genai SDK can wrap the underlying httpx exception rather
    than let it propagate directly -- the message-text fallback must still
    catch the specific SSL failure mode this fix targets."""
    from csg.discovery.gemini_keys import is_connection_error

    assert is_connection_error(
        Exception("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
    )
    assert not is_connection_error(Exception("400 Bad Request: invalid argument"))
