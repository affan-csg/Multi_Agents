"""Regressions for the consolidated research-quality pass (2026-12-06).

Every company, page and reply here is invented unless a test says it reads the
saved live-run data under ``data/live_test`` (those skip when it is absent).
Nothing reaches the network, a model or a database.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from csg import (aliases, db, evidence_strength, export_excel, headcount, handoff, references,
                 source_authority)
from csg.discovery import reply_journal, research, site_profile
from csg.models import Company, ProvenanceValue, size_cell, size_text

from test_research_phase2 import (  # noqa: F401 - fixtures
    ABOUT_URL, _FIELD_DATA, _install_client, _payload_for, gemini_keys, quiet_logs,
)

SAVED = Path(__file__).resolve().parents[1] / "data" / "live_test"


def _saved(path: str) -> Path:
    found = SAVED / path
    if not found.exists():
        pytest.skip("the saved live-run data is not present")
    return found


# --- 1. headcount bands ---------------------------------------------------------

@pytest.mark.parametrize("text,low,high", [
    ("500 to 999 employees", 500, 999),
    ("500-999", 500, 999),
    ("1,001 – 5,000 employees", 1001, 5000),
    ("Founded 2018, 51 to 200 employees", 51, 200),
    ("about 700 employees", 700, 700),
    ("2k-5k", 2000, 5000),
])
def test_a_band_is_read_as_a_band(text, low, high):
    assert headcount.range_bounds(text) == (low, high)


def test_open_ended_and_single_values():
    assert headcount.range_bounds("1,000+") == (1000, float("inf"))
    assert headcount.range_record(500) is None and headcount.range_record("700 employees") is None
    assert headcount.range_record("500 to 999 employees")["max"] == 999


def test_bands_disagree_only_when_they_do_not_overlap():
    assert not headcount.bounds_disagree((500, 999), (500, 500))
    assert not headcount.bounds_disagree((500, 999), (700, 700))
    assert headcount.bounds_disagree((500, 999), (5000, 5000))


def _size_payload(prompt):
    data = _payload_for(prompt)
    if "employee_count" in data:
        data.update({
            "employee_count": None, "employee_count_source_url": None, "employee_count_excerpt": None,
            "employee_range": "500 to 999 employees", "employee_range_source_url": ABOUT_URL,
            "employee_range_excerpt": "Acme has 500 to 999 employees",
        })
    return data


def test_a_stated_band_is_kept_as_a_band_and_is_not_a_conflict(gemini_keys, monkeypatch):
    _install_client(monkeypatch, lambda prompt, i: json.dumps(_size_payload(prompt)))
    company = Company(domain="acme.com", name="Acme")
    assert asyncio.run(research.enrich_company_firmographics(company)) is None
    size = company.employee_count
    assert size.value == 500                               # scoring still reads one integer
    assert size.range == {"min": 500, "max": 999, "text": "500 to 999 employees"}
    assert size_text(size) == "500–999" and size_cell(size) == "500–999"
    outcome = company.research_outcomes["employee_range"]
    assert outcome["status"] == "accepted_and_mapped" and outcome["bounds"] == {"min": 500, "max": 999}
    assert not outcome.get("conflict")
    claims = [e["claim"]["employee_range"] for e in company.research_evidence
              if e.get("field") == "employee_range"]
    assert claims == ["500 to 999 employees"]              # no second, exact "500" claim
    assert evidence_strength.accepted_field_strength(
        company.model_dump(mode="json"), "employee_range") != "contradicted"


def test_reconciliation_does_not_flag_a_number_inside_its_own_band():
    from csg import reconciliation

    def conflicts(*values):
        company = Company(domain="acme.com", research_evidence=[
            {"field": "employee_range", "claim": {"employee_range": v}, "source_url": f"https://s{i}.example/a",
             "source_tier": 3, "excerpt": "x"} for i, v in enumerate(values)],
            research_outcomes={"employee_range": {"status": "accepted_and_mapped"}})
        return bool(reconciliation.reconcile_field(company, "employee_range").get("conflicts"))

    assert not conflicts("500 to 999 employees", 500)
    assert not conflicts("500-999", "700 employees")
    assert conflicts("500 to 999 employees", 5000)


def test_a_conflict_recorded_by_the_old_rule_does_not_stand_for_overlapping_bands():
    data = Company(domain="acme.com", employee_count=ProvenanceValue(value=500, source="s"),
                   research_evidence=[{"field": "employee_range", "claim": {"employee_range": "500 to 999 employees"},
                                       "source_url": "https://s.example/a", "source_tier": 3}],
                   research_outcomes={"employee_range": {
                       "status": "accepted_and_mapped", "conflict": True,
                       "conflicts": [{"value": 500}]}}).model_dump(mode="json")
    assert evidence_strength.accepted_field_strength(data, "employee_range") != "contradicted"
    data["research_outcomes"]["employee_range"]["conflicts"] = [{"value": 5000}]
    assert evidence_strength.accepted_field_strength(data, "employee_range") == "contradicted"


# --- 2. company identity and rebrand redirects ----------------------------------------

class _Fetcher:
    """Serves pages by URL; a domain-restricted fetch fails the way SafeSiteFetcher does."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    async def fetch(self, url, *, max_bytes=None, domain=""):
        self.asked.append(url)
        for prefix, (final, body) in self.pages.items():
            if url.startswith(prefix):
                host = final.split("/")[2]
                if domain and not site_profile._host_allowed(host, domain):
                    return site_profile.FetchedPage(url=final, error=f"host_outside_domain: {host}")
                return site_profile.FetchedPage(url=final, status=200, body=body, content_type="text/html")
        return site_profile.FetchedPage(url=url, status=404)


NEW_BRAND_HOME = """<html><head><title>Abnormal AI | Email security</title>
<meta name="description" content="Abnormal uses behavioral AI to protect email, identity, and AI, helping you stop attacks.">
<link rel="canonical" href="https://abnormal.ai/"></head><body><main><h1>Abnormal</h1></main></body></html>"""


def test_a_redirect_to_the_same_brand_is_recorded_once(enable_identity_resolution):
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security")
    fetcher = _Fetcher({"https://abnormalsecurity.com": ("https://abnormal.ai/", NEW_BRAND_HOME)})
    assert asyncio.run(aliases.resolve_identity(company, fetcher)) == ["abnormal.ai"]
    record = company.research_outcomes["_identity"]
    assert record["aliases"] == ["abnormal.ai"] and "redirects to abnormal.ai" in record["proof"]
    asyncio.run(aliases.resolve_identity(company, fetcher))
    assert len(fetcher.asked) == 1                         # read once, not on every call


def test_a_redirect_to_an_unrelated_site_is_not_an_alias(enable_identity_resolution):
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security")
    fetcher = _Fetcher({"https://abnormalsecurity.com": (
        "https://parkingcrew.example/", "<html><title>Domain for sale</title></html>")})
    assert asyncio.run(aliases.resolve_identity(company, fetcher)) == []
    assert company.research_outcomes["_identity"]["aliases"] == []


def test_a_failed_read_records_nothing_so_it_is_tried_again(enable_identity_resolution):
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security")
    assert asyncio.run(aliases.resolve_identity(company, _Fetcher({}))) == []
    assert "_identity" not in company.research_outcomes


def test_the_crawl_follows_a_proven_rebrand(enable_official_site_profile):
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security", research_outcomes={
        "_identity": {"aliases": ["abnormal.ai"], "checked_at": "2026-12-06T00:00:00+00:00"}})
    fetcher = _Fetcher({
        "https://abnormalsecurity.com": ("https://abnormal.ai/", NEW_BRAND_HOME),
        "https://abnormal.ai": ("https://abnormal.ai/", NEW_BRAND_HOME),
    })
    profile = asyncio.run(site_profile.profile_official_site(company, fetcher=fetcher))
    assert profile["status"] == "ok" and profile["alias"] == "abnormal.ai"
    assert "behavioral AI" in company.description          # read from the company's own page
    assert profile["fields"]["description"] == "accepted"


def test_the_saved_abnormal_home_page_is_recognised_as_the_same_company():
    cache = _saved("live/runtime/cache")
    page = next((json.loads(f.read_text(encoding="utf-8")) for f in cache.glob("*.json")
                 if json.loads(f.read_text(encoding="utf-8")).get("url") == "https://abnormalsecurity.com"
                 and json.loads(f.read_text(encoding="utf-8")).get("status") == 200), None)
    if page is None:
        pytest.skip("the saved home page is not present")
    assert aliases.rebrand_alias("abnormalsecurity.com", "Abnormal Security",
                                 page["final_url"], page["body"]) == "abnormal.ai"


def test_a_rebrand_host_is_the_company_itself_even_for_items_stored_before_the_proof():
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security",
                      research_outcomes={"_identity": {"aliases": ["abnormal.ai"]}})
    item = {"source_url": "https://abnormal.ai/about/team", "source_tier": 4}
    assert evidence_strength.item_tier(item, company.model_dump(mode="json")) == 1
    other = {"source_url": "https://notabnormal.ai/x", "source_tier": 4}
    assert evidence_strength.item_tier(other, company.model_dump(mode="json")) == 4


def test_research_grades_a_rebrand_page_as_tier_one(gemini_keys, monkeypatch):
    payload = lambda prompt, i: json.dumps(_payload_for(prompt))  # noqa: E731
    _install_client(monkeypatch, payload)
    company = Company(domain="acme.com", name="Acme",
                      research_outcomes={"_identity": {"aliases": ["acme.ai"], "checked_at": "x"}})
    assert research._source_quality_tier("https://acme.ai/team", "acme.com", {"acme.ai"}) == 1
    assert aliases.stored_aliases(company) == ["acme.ai"]


# --- 3. source authority --------------------------------------------------------------

@pytest.mark.parametrize("url,kind,tier", [
    ("https://www.securityweek.com/abnormal-raises-250-million/", source_authority.EDITORIAL, 3),
    ("https://fortune.com/2025/01/01/x/", source_authority.EDITORIAL, 3),
    ("https://fortune.com/sponsored/x", source_authority.OTHER, 4),
    ("https://www.crunchbase.com/organization/acme", source_authority.DATABASE, 3),
    ("https://www.prnewswire.com/news/acme", source_authority.WIRE, 2),
    ("https://www.sec.gov/Archives/x", source_authority.FILING, 2),
    ("https://some-blog.example/post", source_authority.OTHER, 4),
])
def test_publishers_have_a_kind_and_a_tier(url, kind, tier):
    assert source_authority.kind_of(url) == kind and source_authority.tier_of(url) == tier
    assert research._source_quality_tier(url, "acme.com") == tier


def test_what_one_source_can_settle_depends_on_the_claim():
    ed, db_ = source_authority.EDITORIAL, source_authority.DATABASE
    assert source_authority.settles_alone(ed, "funding") and source_authority.settles_alone(ed, "employee_range")
    assert not source_authority.settles_alone(ed, "services")      # a newsroom is no authority on a product page
    assert not source_authority.settles_alone(ed, "technology_stack")
    assert not source_authority.settles_alone(db_, "funding")      # a database copies, it does not report
    assert source_authority.settles_alone(source_authority.OFFICIAL, "services")


# --- 4. one trustworthy source is enough ----------------------------------------------

def _grounded(field, value, url, *, tier, statement=True, **extra):
    return {"field": field, "claim": {field: value}, "source_url": url, "source_tier": tier,
            "confidence": "medium", "evidence_type": "inferred", "excerpt": f"{value} ({url})",
            **({"grounded_statement": True} if statement else {}), **extra}


def _strength(field, items, domain="acme.com", **company_extra):
    company = Company(domain=domain, name="Acme", research_evidence=items,
                      research_outcomes={field: {"status": "accepted_and_mapped"}},
                      **company_extra).model_dump(mode="json")
    return evidence_strength.accepted_field_strength(company, field)


def test_a_reporting_publisher_alone_settles_a_funding_round():
    item = _grounded("funding", "$250M Series D", "https://www.securityweek.com/x", tier=3)
    assert _strength("funding", [item]) == "grounded_authoritative"


def test_the_same_publisher_alone_does_not_settle_what_a_company_sells():
    item = _grounded("services", "Email security", "https://www.securityweek.com/x", tier=3)
    assert _strength("services", [item]) == "weak"


def test_a_company_database_alone_settles_nothing():
    item = _grounded("funding", "$250M Series D", "https://www.crunchbase.com/x", tier=3)
    assert _strength("funding", [item]) == "weak"


def test_the_models_own_assertion_is_never_a_source():
    item = _grounded("funding", "$250M Series D", "https://www.securityweek.com/x", tier=3, statement=False)
    assert _strength("funding", [item]) == "weak"


def test_a_source_that_was_read_and_failed_withdraws_its_unread_sibling():
    good = _grounded("funding", "$250M Series D", "https://www.securityweek.com/x", tier=3)
    bad = _grounded("funding", "$250M Series D", "https://www.reuters.com/y", tier=3,
                    page_check={"result": "not_stated", "values": []})
    assert _strength("funding", [good, bad]) != "grounded_authoritative"


def test_the_companys_own_page_settles_what_it_sells():
    item = _grounded("services", "Email security", "https://acme.com/products", tier=1)
    assert _strength("services", [item]) == "grounded_authoritative"


# --- 5. references: a quotation is only ever page text --------------------------------

def _company_for_references():
    read = {"result": "confirmed", "checked_at": "2026-12-06T10:00:00+00:00", "page_published": "2026-11-01",
            "values": [{"id": "v", "result": "confirmed", "excerpt": "Evan Reiser, Founder & CEO",
                        "currency": "current"}]}
    return Company(domain="acme.com", name="Acme", research_evidence=[
        _grounded("leadership", "Evan Reiser", "https://acme.com/about/team", tier=1, page_check=read),
        _grounded("funding", "$250M Series D", "https://www.securityweek.com/x", tier=3),
    ], research_outcomes={"leadership": {"status": "accepted_and_mapped"},
                          "funding": {"status": "accepted_and_mapped"}}).model_dump(mode="json")


def test_a_page_passage_is_quoted_and_a_grounding_statement_is_not():
    company = _company_for_references()
    [page] = references.field_references(company, "leadership")["references"]
    assert page["page_read"] and page["page_passage"] == "Evan Reiser, Founder & CEO"
    assert page["grounding_statement"] is None and page["published"] == "2026-11-01"
    result = references.field_references(company, "funding")
    [stated] = result["references"]
    assert stated["page_passage"] is None and not stated["page_read"]
    assert stated["grounding_statement"] == "$250M Series D"      # the provider's wording, URL stripped
    assert stated["publisher"] == "securityweek.com" and stated["publisher_kind"] == "editorial"
    assert result["grade"] == "supported"


def test_an_unread_unconfirmed_fact_shows_no_quotation_at_all():
    item = _grounded("industry", "Cybersecurity", "https://blog.example/x", tier=4, statement=False)
    company = Company(domain="acme.com", research_evidence=[item],
                      research_outcomes={"industry": {"status": "accepted_and_mapped"}}).model_dump(mode="json")
    [ref] = references.field_references(company, "industry")["references"]
    assert ref["page_passage"] is None and ref["grounding_statement"] is None


def test_the_dossier_carries_references_and_no_grade():
    from csg import dossier
    company = Company.model_validate(_company_for_references())
    entry = next(e for s in dossier.build_dossier(company)["sections"] for e in s["entries"]
                 if e["field"] == "funding")
    assert entry["status_label"] == "Verified" and "grade" not in entry
    assert entry["references"][0]["url"].startswith("https://www.securityweek")


# --- 6. the one gap call asks for what the profile stage lost -------------------------

def test_the_gap_call_asks_for_core_facts_a_stage_never_answered():
    company = Company(domain="acme.com", research_outcomes={
        "_grounding": {"unavailable_stages": ["profile"]},
        "description": {"status": "not_returned"}, "services": {"status": "not_returned"},
        "hiring_service_fit": {"status": "not_returned"}})
    fields = research._gap_fill_fields(company)
    assert {"description", "services", "hiring_service_fit"} <= set(fields)
    assert len(fields) <= research.RESEARCH_GAP_FIELD_LIMIT
    assert research.RESEARCH_GAP_CALL_BUDGET == 1                  # still one call


def test_a_value_the_provider_gave_is_never_asked_for_again():
    # A rejected value is kept as a model_reported value or a candidate: that is an answer.
    company = Company(domain="acme.com", research_outcomes={
        "_grounding": {"unavailable_stages": ["profile"]},
        "description": {"status": "found_but_rejected"}, "services": {"status": "found_but_rejected"},
        "hiring_service_fit": {"status": "found_but_rejected"}})
    assert not {"description", "services", "hiring_service_fit"} & set(research._gap_fill_fields(company))


def test_a_grounded_profile_stage_changes_nothing_about_the_gap_call():
    company = Company(domain="acme.com", research_outcomes={
        "description": {"status": "found_but_rejected"}})
    assert "description" not in research._gap_fill_fields(company)


# --- 7. what a saved reply keeps ------------------------------------------------------

def test_a_saved_reply_drops_only_the_bulk():
    saved = {"candidates": [{
        "content": {"role": "model", "parts": [{"text": "answer", "thought_signature": "A" * 5000}]},
        "grounding_metadata": {"search_entry_point": {"rendered_content": "<div>" + "x" * 5000},
                               "web_search_queries": ["q"], "grounding_chunks": [{"web": {"uri": "u"}}]}}]}
    out = reply_journal._compact(json.loads(json.dumps(saved)))
    part = out["candidates"][0]["content"]["parts"][0]
    assert part == {"text": "answer"}
    meta = out["candidates"][0]["grounding_metadata"]
    assert "rendered_content" not in meta["search_entry_point"]
    assert meta["web_search_queries"] == ["q"] and meta["grounding_chunks"]


def test_the_saved_abnormal_replies_shrink_by_four_fifths_and_replay():
    from google.genai import types
    db_file = _saved("live/calls.sqlite")
    rows = sqlite3.connect(db_file).execute(
        "select payload from checkpoints where key like 'reply:abnormalsecurity.com:%'").fetchall()
    before = after = 0
    for (payload,) in rows:
        for entry in json.loads(payload)["replies"]:
            before += len(json.dumps(entry["response"]))
            slim = reply_journal._compact(json.loads(json.dumps(entry["response"])))
            after += len(json.dumps(slim))
            replay = types.GenerateContentResponse.model_validate(slim)
            original = types.GenerateContentResponse.model_validate(entry["response"])
            assert replay.text == original.text
            assert research._gemini_grounding_shape(replay) == research._gemini_grounding_shape(original)
    assert after < before * 0.25


def test_reply_cost_counts_empty_queries_and_tokens():
    from google.genai import types
    response = types.GenerateContentResponse.model_validate({
        "candidates": [{"content": {"role": "model", "parts": [{"text": "x"}]},
                        "grounding_metadata": {"web_search_queries": ["\"acme\" funding", "OR OR", "OR"]}}],
        "usage_metadata": {"thoughts_token_count": 15400, "candidates_token_count": 5529,
                           "prompt_token_count": 2984}})
    summary = research._reply_summary(response, replayed=False)
    assert summary["thinking_tokens"] == 15400 and summary["answer_tokens"] == 5529
    assert summary["empty_queries"] == 2 and summary["queries"] == 3


def test_the_request_experiments_are_off_unless_asked_for(monkeypatch):
    monkeypatch.delenv("RESEARCH_GEMINI_THINKING_LEVEL", raising=False)
    monkeypatch.delenv("RESEARCH_COMPACT_ANSWERS", raising=False)
    assert research._request_config() == {"temperature": 0.1, "tools": [{"google_search": {}}]}
    assert "Compact answer" not in research._render_prompt("acme.com", "Acme", ("description",), "")
    monkeypatch.setenv("RESEARCH_GEMINI_THINKING_LEVEL", "low")
    monkeypatch.setenv("RESEARCH_COMPACT_ANSWERS", "true")
    assert research._request_config()["thinking_config"] == {"thinking_level": "LOW"}
    assert "Compact answer" in research._render_prompt("acme.com", "Acme", ("description",), "")
    # grounding rules are untouched by either
    assert "google_search" in json.dumps(research._request_config())


def test_a_compact_answer_without_excerpts_is_validated_exactly_as_before(gemini_keys, monkeypatch):
    def reply(prompt, i):
        data = _payload_for(prompt)
        return json.dumps({k: v for k, v in data.items() if not k.endswith("_excerpt")})
    # the fake grounding segment is the whole reply, so values are still stated by it
    _install_client(monkeypatch, reply)
    company = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(company))
    assert company.research_outcomes["official_website"]["status"] == "accepted_and_mapped"
    assert company.research_outcomes["headquarters"]["status"] == "accepted_and_mapped"


# --- 8. exports keep held contacts out of outreach-shaped columns ---------------------

class _Conn:
    def close(self): ...


SCORE = {"run_id": "r1", "domain": "acme.com", "name": "Acme", "tier": "A", "score": 70.0,
         "industry": "Software", "region": "US", "hq_state": "TX", "ats_provider": None,
         "employee_count": {"value": 500, "range": {"min": 500, "max": 999}},
         "revenue": None, "funding": None, "metrics": {"req_count": 3}, "hiring_signal": "confirmed",
         "dimensions": {}, "explanation": []}
CONTACT = {"email": "jane@acme.com", "first_name": "Jane", "last_name": "Doe", "position": "VP Talent"}


def _stub(monkeypatch, ready: bool):
    monkeypatch.setattr(db, "get_scores", lambda c, r: [SCORE])
    monkeypatch.setattr(db, "contacts_by_domain", lambda c, d: {"acme.com": [CONTACT]})
    monkeypatch.setattr(db, "companies_by_domain", lambda c, d: {"acme.com": Company(domain="acme.com")})
    monkeypatch.setattr(db, "get_qualification", lambda *a: None)
    reasons = [] if ready else [{"code": "research_evidence_weak", "detail": "only 20% supported"}]
    monkeypatch.setattr(handoff, "decide", lambda *a, **k: handoff.Decision(ready, reasons))


def _sheet_rows(ws, start=2):
    return [[c.value for c in row] for row in ws.iter_rows(min_row=start)]


def test_a_held_companys_contacts_leave_the_main_sheet(monkeypatch):
    _stub(monkeypatch, ready=False)
    wb = load_workbook(BytesIO(export_excel.to_bytes(_Conn(), "r1")))
    main = wb.worksheets[0]
    keys = [k for k, _ in export_excel.COLUMNS]
    row = dict(zip(keys, _sheet_rows(main)[0]))
    assert row["contact_email"] in (None, "") and row["outreach_ready"] is False
    assert row["employee_count"] == "500–999"             # a band is shown as a band
    assert "Held for review" in row["contact_status"]
    assert "jane@acme.com" not in json.dumps(_sheet_rows(main), default=str)
    held = wb[export_excel.HELD_SHEET]
    assert "NOT CLEARED FOR OUTREACH" in held["A1"].value
    held_rows = _sheet_rows(held, start=4)
    assert held_rows[0][4] == "jane@acme.com" and "research_evidence_weak" in held_rows[0][6]


def test_a_ready_companys_contacts_stay_on_the_main_sheet(monkeypatch):
    _stub(monkeypatch, ready=True)
    wb = load_workbook(BytesIO(export_excel.to_bytes(_Conn(), "r1")))
    assert export_excel.HELD_SHEET not in wb.sheetnames
    row = dict(zip([k for k, _ in export_excel.COLUMNS], _sheet_rows(wb.worksheets[0])[0]))
    assert row["contact_email"] == "jane@acme.com" and row["contact_status"] == "Cleared for outreach"


# --- 9. concurrency is configurable and defaults to what was measured -----------------

def test_enrichment_concurrency_defaults_to_two_and_reads_the_environment(monkeypatch):
    import importlib
    from csg import discover
    assert discover.ENRICH_CONCURRENCY == 2
    monkeypatch.setenv("RESEARCH_ENRICH_CONCURRENCY", "5")
    try:
        assert importlib.reload(discover).ENRICH_CONCURRENCY == 5
    finally:
        monkeypatch.delenv("RESEARCH_ENRICH_CONCURRENCY")
        importlib.reload(discover)


def test_compact_addendum_overrides_the_evidence_array_instruction(monkeypatch):
    monkeypatch.setenv("RESEARCH_COMPACT_ANSWERS", "true")
    prompt = research._render_prompt("acme.com", "Acme", ("description",), "")
    tail = prompt[prompt.index("Compact answer"):]
    assert "OVERRIDES every earlier instruction" in tail and "empty arrays" in tail
    assert "_source_url" in tail  # sources are still required


def test_a_page_that_does_not_state_a_claim_is_unsupported_not_contradicted():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location(
        "arm_exp", pathlib.Path(__file__).parents[1] / "scripts" / "live_arm_experiment.py")
    src = pathlib.Path(spec.origin).read_text(encoding="utf-8")
    assert 'why == "contradicted"' in src and 'why in ("unsupported", "not_meaningful")' in src


@pytest.fixture(autouse=True)
def _nothing_recorded(monkeypatch):
    """The stub connections here hold no job rows: the store is readable and the run has no recorded
    Top-N selection. (A store that cannot be read stops an export; see test_selection_safety.py.)"""
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)
