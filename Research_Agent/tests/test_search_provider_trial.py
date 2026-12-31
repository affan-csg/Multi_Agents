"""The limits of scripts/search_provider_trial.py: money, what may be sent, and what may be kept."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from csg.model_guard import GEMINI_MODEL

_spec = importlib.util.spec_from_file_location(
    "search_provider_trial", Path(__file__).resolve().parents[1] / "scripts" / "search_provider_trial.py")
trial = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trial)

FLEX = {"headers": {"X-Vertex-AI-LLM-Shared-Request-Type": "flex"}}
READ = "\nRESULTS\n=== RESULT 1"


def config(**changes):
    return {"max_output_tokens": 1000, "http_options": FLEX, **changes}


class Google:
    """Stands in for the paid client."""

    def __init__(self, fail=False):
        self.sent = 0
        self.aio = SimpleNamespace(models=self)
        self.fail = fail

    async def generate_content(self, **_request):
        self.sent += 1
        if self.fail:
            raise TimeoutError
        return SimpleNamespace(candidates=[], usage_metadata=SimpleNamespace(
            prompt_token_count=1000, candidates_token_count=100, thoughts_token_count=0,
            cached_content_token_count=0, tool_use_prompt_token_count=0, total_token_count=1100,
            traffic_type="ON_DEMAND_FLEX"))


def ask(ledger, google, *, arm="exa", contents=READ, model=GEMINI_MODEL, **changes):
    client = trial.guarded_client(google, ledger, arm, [])
    return asyncio.run(client.aio.models.generate_content(model=model, contents=contents, config=config(**changes)))


def test_a_limit_that_is_given_stops_before_sending(tmp_path):
    ledger, google = trial.Ledger(tmp_path / "b.jsonl", 0.005), Google()
    with pytest.raises(trial.Stopped):
        ask(ledger, google)
    assert google.sent == 0 and ledger.spent == 0


def test_without_a_limit_every_request_is_still_recorded(tmp_path):
    ledger, google = trial.Ledger(tmp_path / "a.jsonl", float("inf")), Google()
    ask(ledger, google)
    assert google.sent == 1 and ledger.spent > 0


def test_every_arm_and_every_later_run_shares_one_ledger(tmp_path):
    path = tmp_path / "spend.jsonl"
    first = trial.Ledger(path, 10)
    ask(first, Google())
    assert 0 < first.spent < 0.01
    assert trial.Ledger(path, 10).spent == pytest.approx(first.spent)


def test_arms_running_side_by_side_see_each_others_spending(tmp_path):
    path = tmp_path / "spend.jsonl"
    one, two = trial.Ledger(path, 1.0), trial.Ledger(path, 1.0)
    first = one.reserve(0.6, "exa")
    with pytest.raises(trial.Stopped):
        two.reserve(0.6, "serper")
    one.settle(first, 0.1, "exa", "done")
    two.reserve(0.6, "serper")
    assert one.spent == pytest.approx(0.7) and not path.with_suffix(".lock").exists()


def test_a_failed_or_unfinished_request_is_counted_in_full(tmp_path):
    path = tmp_path / "spend.jsonl"
    ledger = trial.Ledger(path, 10)
    with pytest.raises(TimeoutError):
        ask(ledger, Google(fail=True))
    most = len(READ) / 2.5 * trial._IN + 1000 * trial._OUT
    assert ledger.spent == pytest.approx(most)
    ledger.reserve(0.5, "exa")                      # the program stops here
    assert trial.Ledger(path, 10).spent == pytest.approx(most + 0.5)


@pytest.mark.parametrize("changes", [
    {"tools": [{"google_search": {}}]}, {"model": "gemini-pro"}, {"http_options": {}},
    {"max_output_tokens": 60_000}, {"max_output_tokens": None}, {"contents": "find the CEO"}])
def test_nothing_but_the_reading_of_results_on_flex_is_ever_sent(tmp_path, changes):
    google = Google()
    with pytest.raises(RuntimeError):
        ask(trial.Ledger(tmp_path / "s.jsonl", 10), google, **changes)
    assert google.sent == 0


def test_the_control_sends_nothing(tmp_path):
    google = Google()
    with pytest.raises(TimeoutError):
        ask(trial.Ledger(tmp_path / "s.jsonl", 10), google, arm=trial.CONTROL)
    assert google.sent == 0


@pytest.mark.parametrize("mode,kept", [("record", 1), ("read", 0)])
def test_provider_answers_are_never_kept_and_pages_only_in_the_control(tmp_path, monkeypatch, mode, kept):
    sent = []

    async def send(_transport, request):
        sent.append(request.url.host)
        return httpx.Response(200, content=b"text", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", httpx.HTTPTransport.handle_request)
    trial.install_web(tmp_path / "web", mode)

    async def fetch():
        async with httpx.AsyncClient() as client:
            for url in ("https://api.exa.ai/search", "https://google.serper.dev/search",
                        "https://aiplatform.googleapis.com/x", "https://northwind.com/"):
                await client.get(url)
    asyncio.run(fetch())
    assert len(sent) == 4 and len(list((tmp_path / "web").iterdir())) == kept


def test_offline_nothing_is_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", httpx.AsyncHTTPTransport.handle_async_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", httpx.HTTPTransport.handle_request)
    trial.install_web(tmp_path / "web", "offline")
    with pytest.raises(httpx.ConnectError):
        httpx.get("https://northwind.com/")


def test_a_comparison_holds_no_value_a_provider_returned():
    from csg.models import Company

    def company(size):
        return Company(domain="northwind.com", employee_count={"value": size, "source": "s", "confidence": "low"})
    out = trial.compare(company(100), company(120))
    assert out["headcount_within_25pct"] is True
    assert "120" not in json.dumps(out)


def test_a_providers_own_page_copy_does_not_count_towards_the_pass_mark(monkeypatch):
    from csg import evidence_strength
    from csg.discovery import pipeline_v2
    from csg.models import Company

    monkeypatch.setattr(pipeline_v2, "all_fields", lambda: ("funding",))
    monkeypatch.setattr(pipeline_v2, "_status", lambda _c, _f: next(iter(pipeline_v2._ACCEPTED)))
    monkeypatch.setattr(evidence_strength, "accepted_field_strength", lambda data, _f: (
        next(iter(evidence_strength.SUPPORTED_CLASSES))
        if data["research_evidence"][0].get("page_check") else "weak"))

    def counted(check):
        out = trial.facts(Company(domain="northwind.com", research_evidence=[
            {"field": "funding", "source_text": "page_text", "page_check": check}]))
        return len(out["verified"]), len(out["verified_strict"])
    assert counted({"result": "confirmed", "read_by": "exa"}) == (1, 0)
    assert counted({"result": "confirmed"}) == (1, 1)


def test_the_stand_in_reader_names_only_people_the_request_names():
    text = ("rules\nRESULTS\n=== RESULT 1: https://a.example/team ===\nNorthwind team\n"
            "Dana Fox - Chief Financial Officer at Northwind\n=== RESULT 2: https://b.example/x ===\nKim Hale spoke.")
    people = [("Dana Q. Fox", "CFO"), ("Dana Fox", "Finance chief"), ("Sam Reed", "CTO"), ("Kim Hale", "VP, Sales")]
    said = {p["name"]: p for p in trial.stand_in_reader(text, people)["leadership"]}
    assert set(said) == {"Dana Fox", "Kim Hale"}
    assert said["Dana Fox"]["title"] == "Chief Financial Officer"      # the source's words, not the control's
    assert said["Dana Fox"]["source_url"] == "https://a.example/team"
    assert trial.stand_in_reader(text, [("Sam Reed", "CTO")]) == {}


def test_the_leadership_test_keeps_the_search_keys_and_no_real_gemini_key(monkeypatch):
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "EXA_API_KEY", "SERPER_API_KEY"):
        monkeypatch.setenv(name, "real")
    monkeypatch.setattr(trial.sys, "path", list(trial.sys.path))
    saved = dict(trial.os.environ)
    try:
        trial.isolate(True, searches=True)
        got = {n: trial.os.environ[n] for n in ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "EXA_API_KEY", "SERPER_API_KEY")}
    finally:
        trial.os.environ.clear()
        trial.os.environ.update(saved)
    assert got == {"GEMINI_API_KEY": "rehearsal", "GEMINI_API_KEY_2": "", "EXA_API_KEY": "real", "SERPER_API_KEY": "real"}
