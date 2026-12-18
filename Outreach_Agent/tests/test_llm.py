"""outreach.llm -- the Outreach Agent's single Gemini access point.

Every test is offline: the conftest guard (``_hermetic_llm``) removes every provider key, blocks
``llm.make_gemini_client`` and ``google.genai.Client``, and turns the retry pause into a no-op. A test that needs a
client patches ``llm.make_gemini_client`` with a fake; one that forgets fails LOUDLY (see
``test_the_live_gemini_guard_fails_loudly``) instead of calling Google.
"""

from __future__ import annotations

import ast
import logging
import re
import threading
from pathlib import Path

import httpx
import pytest
from google.genai import errors as genai_errors

from outreach import llm, personalize
from outreach.conversation import classifier

SECRET = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKE12345"
PROMPT = "PROMPT-WITH-PROSPECT-DATA jane@acme.com"


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeClient:
    """A scripted stand-in for the genai client. ``script`` items are returned (text / FakeResponse) or raised
    (exceptions), one per call; the last item repeats."""

    def __init__(self, script, record=None):
        self.script = list(script)
        self.calls: list[dict] = []
        self.models = self
        self._record = record

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script[min(len(self.calls), len(self.script)) - 1]
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, FakeResponse) else FakeResponse(item)


@pytest.fixture
def install(monkeypatch):
    """Set GEMINI_API_KEY and route ``llm.make_gemini_client`` to a scripted FakeClient. Returns (client, keys)."""
    def _install(script, key=SECRET):
        monkeypatch.setenv("GEMINI_API_KEY", key)
        client = FakeClient(script)
        keys: list[str] = []

        def make(api_key):
            keys.append(api_key)
            return client

        monkeypatch.setattr(llm, "make_gemini_client", make)
        return client, keys
    return _install


@pytest.fixture
def sleeps(monkeypatch):
    seen: list[float] = []
    monkeypatch.setattr(llm, "_sleep", lambda s: seen.append(s))
    return seen


def api_error(code, status="", message="boom", details=None):
    body = {"error": {"code": code, "status": status, "message": message, **(details or {})}}
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, body)


# --- client / key ----------------------------------------------------------------------------------------

def test_client_uses_agent_platform_express_mode(monkeypatch):
    captured = {}

    class Fake:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("google.genai.Client", Fake)
    # conftest's guard replaced llm.make_gemini_client; the real factory is kept on it for exactly this test.
    llm.make_gemini_client.real_make_gemini_client("test-key")


    assert captured == {"enterprise": True, "api_key": "test-key"}
    assert llm.GEMINI_MODEL == "gemini-3.8-flash"


def test_success_uses_the_single_key_model_prompt_and_a_timeout(install):
    client, keys = install(["SUBJECT: Hi\n\nBODY: there"])

    result = llm.generate(PROMPT)

    assert result.ok and result.text.startswith("SUBJECT")
    assert result.failure is None and result.attempts == 1
    assert keys == [SECRET]
    (call,) = client.calls
    assert call["model"] == llm.GEMINI_MODEL and call["contents"] == PROMPT
    assert call["config"].http_options.timeout == int(llm.REQUEST_TIMEOUT_SECONDS * 1000)  # milliseconds
    assert llm.last_failure() is None


def test_missing_key_is_no_key_and_never_builds_a_client(monkeypatch):
    # The conftest guard would fail the test loudly if a client were built.
    result = llm.generate(PROMPT)
    assert not result.ok and result.failure.code == "no_key"
    assert llm.last_failure().code == "no_key"
    assert "GEMINI_API_KEY" in result.failure.message


def test_a_blank_key_counts_as_missing(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    assert llm.generate(PROMPT).failure.code == "no_key"


def test_numbered_gemini_keys_are_never_read_or_used(install, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_2", "second-key-must-not-be-used")
    monkeypatch.setenv("GEMINI_API_KEY_3", "third-key-must-not-be-used")
    # Without GEMINI_API_KEY itself, the numbered ones do not stand in for it.
    assert llm.generate(PROMPT).failure.code == "no_key"

    client, keys = install(["SUBJECT: a\n\nBODY: b"], key="the-only-key")
    llm.generate(PROMPT)
    assert keys == ["the-only-key"]


def test_other_providers_keys_are_ignored(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "TAVILY_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "x" * 24)
    result = llm.generate(PROMPT)
    assert result.failure.code == "no_key"


def test_the_live_gemini_guard_fails_loudly(monkeypatch):
    """The conftest guard, proven: a key is set, nothing is stubbed -> the test FAILS (a BaseException that
    ``generate`` does not swallow) rather than reaching Google or quietly becoming an ``error`` result."""
    monkeypatch.setenv("GEMINI_API_KEY", "some-key")
    with pytest.raises(pytest.fail.Exception, match="LIVE GEMINI CALL BLOCKED"):
        llm.generate(PROMPT)

    from google import genai
    with pytest.raises(pytest.fail.Exception, match="LIVE GEMINI CALL BLOCKED"):
        genai.Client(enterprise=True, api_key="some-key")


# --- failure codes ---------------------------------------------------------------------------------------

_PER_DAY = {"details": [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}
_PER_MINUTE = {"details": [{"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]}]}


@pytest.mark.parametrize("exc, code, status", [
    (api_error(401, "UNAUTHENTICATED"), "auth", 401),
    (api_error(403, "PERMISSION_DENIED"), "auth", 403),
    (api_error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."), "auth", 400),
    (api_error(429, "RESOURCE_EXHAUSTED", "quota", _PER_DAY), "quota_daily", 429),
    (api_error(429, "RESOURCE_EXHAUSTED", "You exceeded your current quota, please check your plan"),
     "quota_daily", 429),
    (api_error(429, "RESOURCE_EXHAUSTED", "slow down", _PER_MINUTE), "rate_limited", 429),
    (api_error(500, "INTERNAL"), "unavailable", 500),
    (api_error(503, "UNAVAILABLE"), "unavailable", 503),
    (api_error(504, "DEADLINE_EXCEEDED"), "unavailable", 504),
    (api_error(400, "INVALID_ARGUMENT", "bad prompt"), "bad_request", 400),
    (api_error(404, "NOT_FOUND", "model not found"), "bad_request", 404),
    (httpx.ConnectError("refused"), "unavailable", None),
    (httpx.ReadTimeout("slow"), "unavailable", None),
    (TimeoutError("slow"), "unavailable", None),
    (ConnectionResetError("reset"), "unavailable", None),
    (ValueError("something else"), "error", None),
])
def test_provider_errors_map_to_explicit_codes(install, exc, code, status):
    install([exc])
    result = llm.generate(PROMPT)
    assert result.failure.code == code
    assert result.failure.http_status == status
    assert llm.last_failure() == result.failure


@pytest.mark.parametrize("response", [None, "", "   \n", FakeResponse(None)])
def test_empty_or_blocked_response_is_empty_response(install, response):
    client, _ = install([response if response is not None else FakeResponse(None)])
    result = llm.generate(PROMPT)
    assert result.failure.code == "empty_response" and result.text is None
    assert len(client.calls) == 1  # asking again for the same prompt is pointless


def test_every_documented_provider_code_is_producible_and_described():
    assert set(llm.PROVIDER_CODES) == {
        "no_key", "auth", "quota_daily", "rate_limited", "unavailable", "empty_response", "bad_request", "error"}
    for code in (*llm.PROVIDER_CODES, *llm.CALLER_CODES):
        assert llm.LlmFailure(code=code).message  # a safe human sentence for each


def test_a_success_clears_the_previous_failure(install):
    install([api_error(401, "UNAUTHENTICATED")])
    assert llm.generate(PROMPT).failure.code == "auth"
    assert llm.last_failure().code == "auth"
    install(["fine"])
    assert llm.generate(PROMPT).ok
    assert llm.last_failure() is None


# --- retry policy ----------------------------------------------------------------------------------------

def test_rate_limit_is_retried_once_and_can_then_succeed(install, sleeps):
    client, _ = install([api_error(429, "RESOURCE_EXHAUSTED", "slow", _PER_MINUTE), "recovered"])
    result = llm.generate(PROMPT)
    assert result.ok and result.text == "recovered" and result.attempts == 2
    assert len(client.calls) == 2 and len(sleeps) == 1


@pytest.mark.parametrize("exc", [api_error(503, "UNAVAILABLE"), api_error(500, "INTERNAL"),
                                 httpx.ConnectError("refused"), api_error(429, "RESOURCE_EXHAUSTED", "x", _PER_MINUTE)])
def test_a_persistent_transient_failure_is_tried_exactly_twice(install, sleeps, exc):
    client, _ = install([exc])
    result = llm.generate(PROMPT)
    assert result.failure.code in ("unavailable", "rate_limited")
    assert len(client.calls) == 2 == result.attempts == result.failure.attempts  # one retry, never more
    assert len(sleeps) == 1


@pytest.mark.parametrize("exc", [
    api_error(401, "UNAUTHENTICATED"), api_error(403, "PERMISSION_DENIED"),
    api_error(429, "RESOURCE_EXHAUSTED", "quota", _PER_DAY),
    api_error(400, "INVALID_ARGUMENT", "bad"), ValueError("odd"),
])
def test_auth_daily_quota_and_other_errors_are_never_retried(install, sleeps, exc):
    client, _ = install([exc])
    result = llm.generate(PROMPT)
    assert len(client.calls) == 1 and result.attempts == 1
    assert sleeps == []


def test_no_key_makes_no_call_and_no_pause(sleeps):
    assert llm.generate(PROMPT).failure.code == "no_key"
    assert sleeps == []


def test_retry_delay_is_short_and_capped_at_ten_seconds(install, sleeps):
    # a quota violation entry AND a retryDelay entry in the same details array
    install([api_error(429, "RESOURCE_EXHAUSTED", "slow",
                       {"details": [_PER_MINUTE["details"][0], {"retryDelay": "55s"}]}), "ok"])
    assert llm.generate(PROMPT).ok
    assert sleeps == [llm.MAX_RETRY_DELAY_SECONDS] == [10.0]


def test_default_and_hinted_delays_stay_within_the_cap(install, sleeps):
    install([api_error(503, "UNAVAILABLE"), "ok"])
    llm.generate(PROMPT)
    assert sleeps and 0 <= sleeps[0] <= llm.MAX_RETRY_DELAY_SECONDS
    assert llm.MAX_RETRIES == 1 and llm.MAX_RETRY_DELAY_SECONDS == 10.0
    assert all(0 < d <= llm.MAX_RETRY_DELAY_SECONDS for d in llm.DEFAULT_RETRY_DELAY_SECONDS.values())


# --- secrets ---------------------------------------------------------------------------------------------

def test_redact_removes_the_configured_key_and_key_shaped_tokens(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "my-own-configured-key-value")
    text = (f"error calling https://x/y?key={SECRET}&alt=json with my-own-configured-key-value and "
            "Bearer abcdefghijklmnop1234 plus sk-ant-api03-ABCDEFGHIJKLMNOP and gsk_ABCDEFGHIJKLMNOP and api_key: 'zzzzzzzzzzzz'")
    out = llm.redact(text)
    for leaked in (SECRET, "my-own-configured-key-value", "abcdefghijklmnop1234", "ABCDEFGHIJKLMNOP", "zzzzzzzzzzzz"):
        assert leaked not in out
    assert "[redacted]" in out
    assert len(llm.redact("x" * 5000)) <= 303
    assert llm.redact(None) == ""


def test_a_key_inside_a_provider_exception_never_reaches_results_logs_or_events(install, caplog):
    leaky = api_error(500, "INTERNAL", f"upstream failed for key={SECRET} at https://g.example/v1?key={SECRET}")
    install([leaky, leaky])
    with caplog.at_level(logging.DEBUG):
        result = llm.generate(PROMPT)

    assert result.failure.code == "unavailable"
    blob = " | ".join([repr(result), str(result.failure), repr(result.failure), str(result.failure.as_detail()),
                       llm.describe_failure(), caplog.text])
    assert SECRET not in blob and "AIza" not in blob
    assert "PROMPT-WITH-PROSPECT-DATA" not in blob and "jane@acme.com" not in blob  # prompts are never logged
    assert "upstream failed" not in blob  # raw provider text is never copied out


def test_failure_logs_carry_only_fixed_fields(install, caplog):
    install([api_error(401, "UNAUTHENTICATED", "key rejected")])
    with caplog.at_level(logging.DEBUG, logger="outreach.llm"):
        with llm.purpose("revision"):
            llm.generate(PROMPT)
    lines = [r.getMessage() for r in caplog.records if r.name == "outreach.llm"]
    assert lines == ["llm_failure purpose=revision code=auth http_status=401 attempts=1 model=gemini-3.8-flash"]


def test_the_result_repr_never_shows_the_response_text(install):
    install(["SUBJECT: secret subject\n\nBODY: secret body"])
    assert "secret" not in repr(llm.generate(PROMPT))


# --- context isolation -----------------------------------------------------------------------------------

def test_failure_and_purpose_are_isolated_between_concurrent_requests(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    both_in = threading.Barrier(2, timeout=10)
    seen: dict[str, tuple] = {}

    def make(_key):
        class C:
            models = None

            def __init__(self):
                self.models = self

            def generate_content(self, **kw):
                both_in.wait()  # both requests are mid-flight at the same moment
                if kw["contents"] == "ok-prompt":
                    return FakeResponse("fine")
                raise api_error(401, "UNAUTHENTICATED")
        return C()

    monkeypatch.setattr(llm, "make_gemini_client", make)

    def worker(name, prompt, label):
        with llm.purpose(label):
            result = llm.generate(prompt)
            both_in_done.wait()
            seen[name] = (result.ok, llm.last_failure(), llm._purpose.get())

    both_in_done = threading.Barrier(2, timeout=10)
    a = threading.Thread(target=worker, args=("a", "ok-prompt", "drafting"))
    b = threading.Thread(target=worker, args=("b", "bad-prompt", "classification"))
    a.start(); b.start(); a.join(15); b.join(15)

    assert seen["a"][0] is True and seen["a"][1] is None and seen["a"][2] == "drafting"
    assert seen["b"][0] is False and seen["b"][1].code == "auth" and seen["b"][1].purpose == "classification"
    assert seen["b"][2] == "classification"


def test_purpose_labels_nest_and_restore():
    assert llm._purpose.get() == "llm"
    with llm.purpose("drafting"):
        with llm.purpose("followup"):
            assert llm._purpose.get() == "followup"
        assert llm._purpose.get() == "drafting"
    assert llm._purpose.get() == "llm"


# --- compatibility wrappers keep their signature --------------------------------------------------------

def test_call_llm_wrappers_take_one_argument_and_return_text_or_none(install):
    install(["hello", api_error(401, "UNAUTHENTICATED")])
    assert personalize._call_llm("p") == "hello"
    assert classifier._call_llm("p") is None
    assert llm.last_failure().code == "auth"


def test_a_stubbed_model_cannot_expose_a_stale_failure():
    llm.record_failure("auth")
    llm.reset_failure()
    assert llm.last_failure() is None
    assert llm.describe_failure("fallback text") == "fallback text"


# --- no other provider, no rotation, no web-search drafting ----------------------------------------------

SRC = Path(__file__).resolve().parents[1] / "src" / "outreach"


def _string_args_of_env_reads(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            fn = ast.unparse(node.func)
            if fn in ("os.environ.get", "os.getenv", "os.environ.pop", "environ.get") or fn.endswith("environ.setdefault"):
                names.add(node.args[0].value)
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ" \
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            names.add(node.slice.value)
    return names


def test_runtime_code_reads_only_the_one_gemini_key():
    key_vars = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name in _string_args_of_env_reads(tree):
            if "GEMINI" in name or "ANTHROPIC" in name or "GROQ" in name or "TAVILY" in name or "OPENAI" in name:
                key_vars.add(name)
    assert key_vars == {"GEMINI_API_KEY"}


def test_no_other_provider_is_imported_or_called_anywhere_in_runtime_code():
    forbidden = ("anthropic", "groq", "tavily", "openai")
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            for m in mods:
                assert m.split(".")[0] not in forbidden, f"{path.name} imports {m}"
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"api\.groq\.com|api\.tavily\.com|api\.anthropic\.com", text), path.name
        assert "gemini_keys" not in text, path.name


def test_obsolete_modules_prompts_and_parameters_are_gone():
    assert not (SRC / "gemini_keys.py").exists()
    assert not (SRC.parents[1] / "prompts" / "outreach_email_web_search.md").exists()
    assert "use_web_search" not in " ".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py"))
    pyproject = (SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "anthropic" not in pyproject.lower() and "groq" not in pyproject.lower()
    assert "google-genai" in pyproject
