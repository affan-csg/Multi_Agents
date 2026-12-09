"""Regressions for the defects the five-company live run exposed.

Every company, page and reply here is invented. Nothing reaches the network or a
model: the Gemini client, the shared scheduler and the site crawl are stubbed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import pg_harness
from csg import db, discover, evidence_strength, gemini_queue, handoff
from csg.discovery import reply_journal, research, site_profile
from csg.discovery.base import CompanyCandidate
from csg.models import Company
from csg.research_assessment_generation import _company_research_evidence

from test_research_phase2 import (  # noqa: F401 - fixtures
    ABOUT_URL, _install_client, _payload_for, _requested_fields, _response, gemini_keys, quiet_logs,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import call_budget  # noqa: E402

SITE = "https://zentrix.com"


# --- 1. customers ------------------------------------------------------------

JUNK_PAGE = """<html><body><main>
<h2>Customers</h2><p>Browse the case studies</p><p>Enterprise Data &amp; AI</p>
<p>Used by Innovative Companies</p><p>Top Customer Stories</p><p>60%</p>
<p>Manufacturing sites integrated</p><p>AI builders choose Zentrix</p><p>Wren Alder</p>
<p>13x</p><p>Faster model loading</p><p>Read G2 reviews</p>
<img alt="G2 logo" src="g2.svg"><img alt="Zentrix Logo" src="z.svg"><img alt="Wren Alder avatar" src="w.png">
</main></body></html>"""

REAL_PAGE = """<html><body><main>
<h2>Trusted by</h2><p>13x</p><p>Faster model loading</p>
<a href="/customers/orbital-freight"><img alt="Orbital Freight logo" src="o.svg"></a>
<a href="/resources/case-study/quillon-ml-infrastructure">Read the story</a>
<img alt="Quillon" src="q.svg">
<img alt="Harbor Loop logo" src="h.svg"><img alt="G2 logo" src="g2.svg">
<blockquote>great</blockquote><img alt="Wren Alder" src="w.png">
<a href="/customers/stories">More</a>
</main></body></html>"""


def _customers(html: str, url: str = f"{SITE}/customers"):
    return site_profile._extract_customers([site_profile.FetchedPage(url=url, status=200, body=html)], "Zentrix")


def test_headings_slogans_figures_and_people_are_never_customers():
    assert _customers(JUNK_PAGE) == []


def test_a_customer_needs_an_image_naming_it_and_its_own_case_study():
    [fact] = _customers(REAL_PAGE)
    assert fact.value == ["Orbital Freight", "Quillon"]   # no unlinked logo, person or award
    assert fact.basis == site_profile.CUSTOMER_BASIS
    assert "/customers/orbital-freight" in fact.excerpt


def _site_customers(values, **extra):
    return Company(domain="zentrix.com", name="Zentrix", research_evidence=[{
        "evidence_key": "c1", "field": "customers", "criterion": "company_customers",
        "claim": {"customers": values}, "source_url": f"{SITE}/customers", "source_tier": 1,
        "confidence": "high", "evidence_type": "direct", "verification_method": "official_site_fetch", **extra,
    }], research_outcomes={"customers": {
        "status": "accepted_and_mapped", "verification": "official_site_fetch", "value": values,
        "evidence_keys": ["c1"]}})


@pytest.mark.parametrize("values", [
    ["Browse the case studies", "13x"],
    ["Manufacturing sites integrated", "Wren Alder"],   # reads like names; nothing ties them to anything
])
def test_stored_lists_from_the_old_rule_are_not_verified(values):
    data = _site_customers(values).model_dump(mode="json")
    assert evidence_strength.accepted_field_strength(data, "customers") == "weak"
    assert data["research_outcomes"]["customers"]["value"] == values   # the record is left as it was


def test_customers_with_case_study_proof_count():
    data = _site_customers(["Orbital Freight"], extraction=site_profile.CUSTOMER_BASIS).model_dump(mode="json")
    assert evidence_strength.accepted_field_strength(data, "customers") == "page_confirmed"


def test_the_proof_travels_with_the_stored_evidence():
    company = Company(domain="zentrix.com", name="Zentrix")
    site_profile._apply_facts(company, _customers(REAL_PAGE), retrieved_at="2026-12-05T00:00:00+00:00")
    assert company.research_evidence[0]["extraction"] == site_profile.CUSTOMER_BASIS


def test_a_site_pass_saved_under_the_old_rules_is_read_again():
    saved = Company(domain="zentrix.com").model_dump(mode="json")
    payload = {"profile": {"status": "ok", "extractor": "official_site_v2"}, "company": saved}
    assert discover._restore_site_checkpoint(Company(domain="zentrix.com"), payload) is None


# --- 2. hiring fit -------------------------------------------------------------

@pytest.mark.parametrize("claim", [
    "38 of Zentrix's open roles are remote.",
    "Zentrix lists 12 remote engineering jobs.",
    "We're looking for passionate, driven people who love to learn and collaborate in an inclusive work environment.",
    "Zentrix is an equal opportunity employer.",
    "Join our team and enjoy great benefits.",
    "Zentrix provides a data platform for engineers.",
    "Zentrix has roles listed.",
])
def test_careers_copy_and_role_counts_are_not_hiring_fit(claim):
    company = Company(domain="zentrix.com", research_evidence=[{
        "evidence_key": "h", "field": "hiring_service_fit", "criterion": "company_hiring_fit",
        "claim": {"hiring_service_fit": claim}, "source_url": f"{SITE}/careers", "source_tier": 1,
        "confidence": "high", "evidence_type": "direct"}],
        research_outcomes={"hiring_service_fit": {"status": "accepted_and_mapped", "evidence_keys": ["h"]}})
    data = company.model_dump(mode="json")
    assert evidence_strength.accepted_field_strength(data, "hiring_service_fit") == "not_meaningful"
    assert evidence_strength.page_refutation(data, "hiring_service_fit") == "not_meaningful"
    [coverage] = [r for r in handoff.research_reasons(company) if r["code"] == "research_coverage_low"]
    assert "0 of 12" in coverage["detail"] and "hiring_service_fit" in coverage["detail"]
    assert _company_research_evidence(company) == []
    assert (handoff.MIN_CORE_COVERAGE, handoff.MIN_SUPPORTED_SHARE) == (0.75, 0.40)


@pytest.mark.parametrize("claim,accepted", [
    ("Acme is hiring data engineers to expand its platform team", True),
    ("Acme relies on contractors for implementation work", True),
    ("Acme is looking for passionate people who love to learn", False),
    ("38 of Acme's open roles are remote", False),
])
def test_research_only_accepts_a_meaningful_hiring_fit(gemini_keys, monkeypatch, claim, accepted):
    def handler(prompt, _index):
        data = _payload_for(prompt)
        if "hiring_service_fit" in _requested_fields(prompt):
            data.update(hiring_service_fit=claim, hiring_service_fit_source_url=ABOUT_URL,
                        hiring_service_fit_excerpt=claim,
                        research_evidence=[{"field": "hiring_service_fit", "criterion": "company_hiring_fit",
                                            "claim": {"hiring_service_fit": claim}, "source_url": ABOUT_URL,
                                            "excerpt": claim, "evidence_type": "direct", "confidence": "high"}])
        return json.dumps(data)

    _install_client(monkeypatch, handler)
    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))
    outcome = company.research_outcomes["hiring_service_fit"]
    assert (outcome["status"] == "accepted_and_mapped") is accepted, outcome
    if not accepted:
        assert outcome["reason"].startswith("not a meaningful hiring fit")


# --- 3. source ranking ----------------------------------------------------------

@pytest.mark.parametrize("url,tier", [
    ("https://fortune.com/2026/04/29/zentrix-raises/", 3),
    ("https://www.nytimes.com/2026/04/29/technology/zentrix.html", 3),
    ("https://fortune.com/commentary/zentrix-view/", 4),
    ("https://www.forbes.com/councils/forbestechcouncil/2026/zentrix/", 4),
    ("https://fortune.com/sponsored/zentrix/", 4),
    ("https://multiples.vc/private-comps/zentrix", 4),
    ("https://akta.pro/company-profiles/zentrix", 4),
    ("https://fortune.com.evil.example/zentrix", 4),
    ("https://www.prnewswire.com/news-releases/zentrix", 2),
])
def test_publishers_are_ranked_by_whether_they_edit_what_they_print(url, tier):
    assert research._source_quality_tier(url, "zentrix.com") == tier


def test_a_weakly_reported_parent_is_flagged_as_unverified_and_not_promoted():
    company = Company(domain="zentrix.com", name="Zentrix", research_evidence=[{
        "evidence_key": "p", "field": "parent_company", "criterion": "company_parent",
        "claim": {"parent_company": "Orbital Group"}, "source_url": "https://multiples.vc/private-comps/zentrix",
        "source_tier": 4, "confidence": "low", "evidence_type": "direct"}],
        research_outcomes={"parent_company": {"status": "accepted_and_mapped", "evidence_keys": ["p"]}})
    flag = research.enrichment_completeness(company)["ownership_flag"]
    assert flag["verified"] is False and flag["evidence_class"] == "weak"
    assert "weak evidence" in flag["review_reason"]
    facts = (handoff.citable_facts(company) or {}).get("facts", [])
    assert "parent_company" not in [f["field"] for f in facts]
    assert research._source_quality_tier("https://orbital.com/news", "zentrix.com") == 4


# --- 4 and 5. ungrounded replies, durability, resume --------------------------------

def _empty_search(text: str):
    """The observed failure: searches ran, no sources came back."""
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(grounding_metadata=SimpleNamespace(
        grounding_chunks=[], grounding_supports=[], web_search_queries=["zentrix"]))])


def _real_response(text: str, *, grounded: bool = True):
    from google.genai import types

    metadata = {"web_search_queries": ["zentrix"]}
    if grounded:
        metadata |= {"grounding_chunks": [{"web": {"uri": ABOUT_URL}}],
                     "grounding_supports": [{"segment": {"text": text}, "grounding_chunk_indices": [0]}]}
    return types.GenerateContentResponse.model_validate({"candidates": [{
        "content": {"role": "model", "parts": [{"text": text}]}, "grounding_metadata": metadata}]})


class Store(dict):
    def load(self, key):
        return json.loads(self[key]) if key in self else None

    def save(self, key, status, payload):
        self[key] = json.dumps({"status": status, "payload": payload}, default=str)
        return True


def _stage_of(prompt: str) -> str:
    if "TARGETED GAP INVESTIGATION" in prompt:
        return "gap_fill"
    fields = set(_requested_fields(prompt))
    for stage, marker in (("identity", "headquarters"), ("financials", "revenue"), ("profile", "leadership")):
        if marker in fields:
            return stage
    if any(f.startswith(("customers", "partnerships")) for f in fields):
        return "market"
    raise AssertionError(sorted(fields))


def _client(monkeypatch, reply):
    """reply(prompt, index) -> response object; returns the stage of each request."""
    asked: list[str] = []

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs["contents"]
                asked.append(_stage_of(prompt))
                return reply(prompt, len(asked) - 1)

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient())
    return asked


@pytest.fixture
def enrich_env(gemini_keys, monkeypatch):
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0.0)
    monkeypatch.setattr(db, "get_company", lambda conn, domain: None)

    async def no_site(company):
        return {"status": "unreachable", "extractor": site_profile.EXTRACTOR_VERSION}

    monkeypatch.setattr(site_profile, "profile_official_site", no_site)
    monkeypatch.setattr(discover, "log_event", lambda *a, **k: None)


def _enrich(store):
    candidate = CompanyCandidate(domain="acme.com", name="Acme", source="test",
                                 discovered_at=datetime.now(timezone.utc))
    pairs, _, failures = asyncio.run(discover._enrich_all(
        None, [candidate], "us", None, checkpoint_load=store.load, checkpoint_save=store.save, run_id="r1"))
    return pairs[0][1], failures


def _expiring_scheduler(monkeypatch, *, sends_before_expiry: int):
    """The live failure: after the database token expired, recording the reply
    that was in flight failed, and no later request could be reserved."""
    state = {"reserved": 0, "expired": False}

    def reserve():
        if state["expired"]:
            raise gemini_queue.GeminiQueueUnavailable("JWT expired")
        state["reserved"] += 1
        return {"wait_seconds": 0}

    def record(*_args, **_kwargs):
        if state["reserved"] >= sends_before_expiry:
            state["expired"] = True
            raise gemini_queue.GeminiQueueUnavailable("JWT expired")
        return {"current_rpm": 1}

    monkeypatch.setattr(gemini_queue, "_reserve", reserve)
    monkeypatch.setattr(gemini_queue, "_record", record)
    monkeypatch.setattr(gemini_queue, "log_event", lambda *a, **k: None)


def test_unsent_stages_are_not_finished_work_and_only_they_are_redone(enrich_env, monkeypatch):
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 1)  # the blind retry is an opt-in switch
    def reply(prompt, index):
        text = json.dumps(_payload_for(prompt))
        return _response(text) if index == 0 else _empty_search(text)

    asked = _client(monkeypatch, reply)
    _expiring_scheduler(monkeypatch, sends_before_expiry=3)
    store = Store()
    company, failures = _enrich(store)

    stages = {s["stage"]: s for s in company.research_outcomes["_metrics"]["stage_metrics"]}
    assert asked == ["identity", "financials", "financials"]
    assert stages["financials"]["reason"] is None      # an answer without grounding is finished work
    # The reply in flight when the token expired was kept, not thrown away.
    assert [r["grounded"] for r in stages["financials"]["replies"]] == [False, False]
    assert stages["financials"]["replies"][0]["queries"] == 1
    assert stages["profile"]["reason"] == "request_error"
    # The first failure was field-level; the unanswered stage must still show.
    assert failures == {"request_error": 1}
    assert store.load("enrich:acme.com")["status"] == "failed"
    assert not discover._enrichment_checkpoint_is_reusable(store.load("enrich:acme.com"))
    kept = store.load("reply:acme.com:financials")["payload"]["replies"] if "reply:acme.com:financials" in store else []
    assert all(r["status"] == reply_journal.CONSUMED for r in kept)

    monkeypatch.setattr(gemini_queue, "_reserve", lambda: {"wait_seconds": 0})
    monkeypatch.setattr(gemini_queue, "_record", lambda *a, **k: {})
    again = _client(monkeypatch, lambda prompt, _i: _response(json.dumps(_payload_for(prompt))))
    resumed, failures = _enrich(store)
    # Financials came back without grounding: that is finished work, so only the stages that
    # were never answered (profile, market) are asked on resume.
    assert "identity" not in again and "financials" not in again and again[:2] == ["profile", "market"]
    assert failures == {}
    assert resumed.research_outcomes["_metrics"]["resumed_stages"] == ["identity", "financials"]
    assert "financials" not in (resumed.research_outcomes["_grounding"].get("unavailable_stages") or [])
    assert discover._enrichment_checkpoint_is_reusable(store.load("enrich:acme.com"))
    third = _client(monkeypatch, lambda prompt, _i: pytest.fail("finished research was requested again"))
    _enrich(store)
    assert third == []


def test_a_record_saved_as_done_with_unsent_stages_is_reopened():
    outcomes = {"_metrics": {"stage_metrics": [
        {"stage": "identity", "reason": None}, {"stage": "financials", "reason": "ungrounded_response"},
        {"stage": "profile", "reason": "request_error"}]}, "_summary": {"status": "needs_review"},
        "headquarters": {"status": "accepted_and_mapped"}}
    saved = {"status": "done", "payload": {"reason": None, "company": {"research_outcomes": outcomes}}}
    assert research.operational_stage_failures(outcomes) == {"profile": "request_error"}
    assert not discover._enrichment_checkpoint_is_reusable(saved)
    outcomes["_metrics"]["stage_metrics"][2]["reason"] = None
    assert discover._enrichment_checkpoint_is_reusable(saved)


def test_a_failed_retry_is_recorded_without_discarding_the_first_reply(enrich_env, monkeypatch):
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 1)  # the blind retry is an opt-in switch
    def reply(prompt, index):
        if index == 0:
            return _empty_search(json.dumps(_payload_for(prompt)))
        if index == 1:
            raise RuntimeError("upstream reset")
        return _response(json.dumps(_payload_for(prompt)))

    _client(monkeypatch, reply)
    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))
    first = company.research_outcomes["_metrics"]["stage_metrics"][0]
    assert (first["reason"], first["retry_error"]) == (None, "request_error")
    assert len(first["replies"]) == 1


def test_a_reply_saved_before_a_crash_is_used_instead_of_bought_again(gemini_keys, monkeypatch):
    asked = _client(monkeypatch, lambda prompt, _i: _real_response(json.dumps(_payload_for(prompt))))
    store = Store()

    def crash(stage, reason):
        raise RuntimeError("database gone")

    def run(callback):
        company = Company(domain="acme.com", name="Acme")
        with reply_journal.use(reply_journal.ReplyJournal("acme.com", store.load, store.save, "v1")):
            asyncio.run(research.enrich_company_firmographics(company, stage_callback=callback))
        return company

    with pytest.raises(RuntimeError):
        run(crash)
    assert len(asked) == 1
    assert store.load("reply:acme.com:identity")["payload"]["replies"][0]["status"] == reply_journal.RECEIVED

    company = run(None)
    stages = {s["stage"]: s for s in company.research_outcomes["_metrics"]["stage_metrics"]}
    assert asked.count("identity") == 1
    assert stages["identity"]["replies"][0]["replayed"] is True
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"
    assert store.load("reply:acme.com:identity")["payload"]["replies"][0]["status"] == reply_journal.CONSUMED


def test_a_saved_ungrounded_reply_is_never_accepted(gemini_keys, monkeypatch):
    store = Store()
    journal = reply_journal.ReplyJournal("acme.com", store.load, store.save, "v1")
    journal.keep("identity", "question", _real_response('{"headquarters": "Austin"}', grounded=False))
    replay = reply_journal.ReplyJournal("acme.com", store.load, store.save, "v1")
    saved = replay.take("identity", "question")
    assert research._extract_gemini_grounding_supports(saved) == {}
    assert research._grounding_retryable(saved)
    assert replay.take("identity", "question") is None            # once per attempt
    assert journal.take("identity", "another question") is None
    other = reply_journal.ReplyJournal("acme.com", store.load, store.save, "v2")
    assert other.take("identity", "question") is None             # asked under other rules

    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRY_DELAY", 0.0)
    _client(monkeypatch, lambda prompt, _i: _real_response(json.dumps(_payload_for(prompt)), grounded=False))
    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))
    accepted = [o for f, o in company.research_outcomes.items()
                if not f.startswith("_") and o.get("status") == "accepted_and_mapped"]
    # Never accepted as grounded or verified: whatever is kept carries the model_reported label.
    assert all(o.get("verification") == "model_reported" for o in accepted)
    assert company.research_outcomes["_summary"]["counts"]["verified"] == 0


@pytest.mark.parametrize("asynchronous", [True, False])
def test_a_paid_reply_survives_a_failure_to_record_it(monkeypatch, asynchronous):
    monkeypatch.setattr(gemini_queue, "_reserve", lambda: {"wait_seconds": 0})
    monkeypatch.setattr(gemini_queue, "_record", lambda *a, **k: (_ for _ in ()).throw(
        gemini_queue.GeminiQueueUnavailable("JWT expired")))
    reply = SimpleNamespace(usage_metadata=None)
    if asynchronous:
        async def request():
            return reply
        got = asyncio.run(gemini_queue.generate_content_async(request, call_kind="test"))
    else:
        got = gemini_queue.generate_content(lambda: reply, call_kind="test")
    assert got is reply


def test_the_test_database_token_outlives_a_long_run():
    body = pg_harness._jwt("secret", "service_role").split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert claims["exp"] - time.time() > 24 * 3600


def test_a_rehearsal_never_shares_a_page_cache_with_a_live_run(tmp_path, monkeypatch):
    import live_gemini_test

    names = ("CSG_RUNTIME_DIR", "RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "GEMINI_API_KEY",
             "HUNTER_API_KEY", "OUTREACH_API_BASE", "TAVILY_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
             "GEMINI_API_KEY_2", "GEMINI_API_KEY_3")
    for name in names:
        monkeypatch.setenv(name, "")                      # restored afterwards
    cluster = SimpleNamespace(rest_url="http://127.0.0.1:1", service_key="local")
    live_gemini_test._environment(cluster, False, tmp_path / "dry")
    assert os.environ["CSG_RUNTIME_DIR"] == str(tmp_path / "dry" / "runtime")


def test_a_replaced_checkpoint_is_kept(tmp_path):
    ledger = call_budget.Ledger(tmp_path / "calls.sqlite", create=True)
    ledger.save_checkpoint("enrich:acme.com", "done", {"attempt": 1})
    ledger.save_checkpoint("enrich:acme.com", "done", {"attempt": 2})
    with ledger._open() as connection:
        history = connection.execute("SELECT payload FROM checkpoint_history").fetchall()
    assert [json.loads(p)["attempt"] for (p,) in history] == [1]
    assert ledger.load_checkpoint("enrich:acme.com")["payload"] == {"attempt": 2}
    assert ledger.used() == 0
