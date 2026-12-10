"""Regression tests: information a reply carried and the pipeline used to lose.

Each section pins one defect found by replaying a real run's saved replies. The
companies and sentences here are invented; the shapes are the ones observed.
Offline: no model call, no network, no database.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from csg import claim_quality, http, recovery
from csg.discovery import grounding_trace, research, site_profile
from csg.models import Company

GROUNDED = "gemini_grounded_search"


def _company() -> Company:
    return Company(domain="acme.com", name="Acme")


# --- 1. a financial amount keeps the label attached to it ----------------------------------

ROUND = "Acme today announced its $150 million Series D funding round at a $4.15 billion valuation."


def test_a_valuation_is_not_rejected_because_the_sentence_also_mentions_funding():
    assert research._financial_value_is_valid("valuation", "$4.15 billion", ROUND) == (True, "")


@pytest.mark.parametrize("field,value,context", [
    ("valuation", "$150 million", ROUND),                       # that amount is the round
    ("funding", "$4.15 billion", ROUND),                        # that amount is the valuation
    ("funding", "$4.85B", "Acme was valued at $4.85B in its latest round."),
    ("revenue", "$50M", "Acme raised $50M in seed funding."),
    ("revenue", "$200M", "Acme reports $200M in ARR."),
    ("valuation", "$90M", "Acme reached annual recurring revenue of $90M."),
])
def test_a_different_financial_concept_is_still_rejected(field, value, context):
    valid, reason = research._financial_value_is_valid(field, value, context)
    assert not valid and "financial metric mismatch" in reason


@pytest.mark.parametrize("field,value,context", [
    ("funding", "$150 million", ROUND),
    ("valuation", "$3 billion", "The deal valued the company at a valuation of over $3 billion."),
    ("arr", "$300M", "Acme crossed $300M in ARR after raising a Series D."),
    ("revenue", "$100M", "Acme raised its guidance; annual revenue of $100M was reported."),
])
def test_the_attached_label_wins_over_a_nearer_unrelated_word(field, value, context):
    assert research._financial_value_is_valid(field, value, context)[0]


# --- 2. a rewording is not a conflict ------------------------------------------------------

@pytest.mark.parametrize("first,second,same_source", [
    ("Acme has 38 open roles on its careers page", "Acme has 38 open roles on its careers page.", False),
    ("Join Acme. We're hiring engineers, researchers, and operators", "engineers, researchers, and operators", True),
    ("Partner engineers joined Acme as an extension of their in-house team and worked in their stack",
     "Acme engages external engineering extensions to build components in their tech stack", True),
])
def test_two_wordings_of_one_statement(first, second, same_source):
    assert claim_quality.same_statement(first, second, same_source=same_source, ignore=("Acme",))


@pytest.mark.parametrize("first,second", [
    ("Acme is open to external contractors.", "Acme does not use external contractors."),
    ("Acme hires engineers through staffing agencies", "Acme hires engineers only in-house, never through agencies"),
    ("Acme has 38 open engineering roles", "Acme has 4 open engineering roles"),
    ("Acme is hiring warehouse drivers in Texas", "Acme outsources payroll to an external vendor"),
])
def test_a_real_disagreement_stays_a_conflict(first, second):
    assert not claim_quality.same_statement(first, second, same_source=True, ignore=("Acme",))


def _hiring_fit(value: str, evidence_claim: str) -> Company:
    url = "https://acme.com/careers"
    company = _company()
    research._apply_firmographics(
        company,
        {"hiring_service_fit": value, "hiring_service_fit_source_url": url,
         "hiring_service_fit_excerpt": value,
         "research_evidence": [{
             "field": "hiring_service_fit", "criterion": "company_hiring_fit",
             "claim": {"hiring_service_fit": evidence_claim}, "source_url": url,
             "excerpt": evidence_claim}]},
        source=recovery.MODEL_REPORTED, allowed_source_urls={url},
        searched_fields={"hiring_service_fit"}, grounding_available=True,
    )
    return company


def test_a_trailing_period_no_longer_rejects_the_hiring_fit():
    sentence = "Acme is hiring software engineers and data engineers"
    company = _hiring_fit(sentence, sentence + ".")
    assert company.research_outcomes["hiring_service_fit"]["status"] == "accepted_and_mapped"


def test_the_full_statement_is_judged_when_the_evidence_only_keeps_a_fragment():
    company = _hiring_fit("We're hiring engineers, researchers, and operators",
                          "engineers, researchers, and operators")
    assert company.research_outcomes["hiring_service_fit"]["status"] == "accepted_and_mapped"


def test_the_quality_rule_still_applies_to_the_full_statement():
    company = _hiring_fit("Acme has 38 open roles live today", "Acme has 38 open roles live today.")
    outcome = company.research_outcomes["hiring_service_fit"]
    assert outcome["status"] == "found_but_rejected"
    assert outcome["reason"].startswith("not a meaningful hiring fit")


# --- 3. each person in a leadership list is judged on their own ----------------------------

PAGE = "https://acme.com/about"


def _leaders() -> list[dict]:
    return [
        {"name": "Jane Doe", "title": "Chief Executive Officer", "source_url": PAGE},
        {"name": "Sam Roe", "title": "Chief Financial Officer", "source_url": PAGE},
        {"name": "Lee Poe", "title": "VP of Engineering", "source_url": PAGE},
        {"name": "No Source", "title": "Chief Operating Officer"},
        {"name": "Dead Link", "title": "Chief Marketing Officer",
         "source_url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"},
    ]


def _grounded_leadership() -> tuple[Company, dict]:
    """Grounding states only the first person, as a one-sentence FINDINGS line does."""
    data = {"leadership": _leaders()}
    company = _company()
    research._apply_firmographics(
        company, data, GROUNDED, {PAGE}, searched_fields={"leadership"},
        grounding_supports={PAGE: ["Jane Doe is Chief Executive Officer of Acme."]},
    )
    return company, data


def _people(company: Company) -> dict[str, dict]:
    return {e["claim"]["name"]: e for e in company.research_evidence
            if e.get("field") == "leadership" and "name" in e.get("claim", {})}


def test_people_grounding_did_not_cover_are_held_until_the_company_page_lists_them():
    company, data = _grounded_leadership()
    assert set(_people(company)) == {"Jane Doe"}

    kept = recovery.accept_unsupported_people(company, data, ("leadership",))

    assert kept == ["Sam Roe", "Lee Poe"]                      # no source, or only a redirect: not kept
    assert set(_people(company)) == {"Jane Doe"}               # not shown as leaders
    outcome = company.research_outcomes["leadership"]
    assert outcome["status"] == "accepted_and_mapped"
    held = outcome["unconfirmed_people"]
    assert [item["claim"]["name"] for item in held] == kept
    for item in held:                                          # kept with their provenance
        assert item["model_reported"] and item["confidence"] == "low" and item["source_url"]


def test_keeping_people_twice_adds_nothing():
    company, data = _grounded_leadership()
    recovery.accept_unsupported_people(company, data, ("leadership",))
    before = len(company.research_evidence)
    assert recovery.accept_unsupported_people(company, data, ("leadership",)) == []
    assert len(company.research_evidence) == before


def test_model_reported_switch_off_keeps_only_grounded_people(monkeypatch):
    company, data = _grounded_leadership()
    monkeypatch.setattr(recovery, "MODEL_REPORTED_ENABLED", False)
    assert recovery.accept_unsupported_people(company, data, ("leadership",)) == []
    assert set(_people(company)) == {"Jane Doe"}


# --- 4. a list stated across several segments ----------------------------------------------

def _customers(supports: dict[str, list[str]]) -> dict:
    company = _company()
    research._apply_firmographics(
        company, {"customers": ["Globex", "Initech"], "customers_source_url": PAGE},
        GROUNDED, set(supports), searched_fields={"customers"}, grounding_supports=supports,
    )
    return company.research_outcomes["customers"]


def test_a_list_is_grounded_when_every_item_has_its_own_segment():
    outcome = _customers({PAGE: ["Globex is a customer of Acme.", "Initech also uses Acme."]})
    assert outcome["status"] == "accepted_and_mapped"
    assert outcome["verification"] == GROUNDED and outcome["value"] == ["Globex", "Initech"]


def test_a_list_with_one_unstated_item_is_not_grounded():
    assert _customers({PAGE: ["Globex is a customer of Acme."]})["status"] == "found_but_rejected"


def test_an_item_stated_only_by_another_source_does_not_count():
    outcome = _customers({
        PAGE: ["Globex is a customer of Acme."],
        "https://elsewhere.example/x": ["Initech is an investor in a different firm."],
    })
    assert outcome["status"] == "found_but_rejected"


# --- 5. the grounding trace is kept --------------------------------------------------------

REPLY_TEXT = (
    "FINDINGS\n"
    "Industry: Acme operates in the software industry (https://redirect.example/a).\n"
    "Leadership: Jane Doe is the CEO of Acme (https://acme.com/team).\n\n"
    "```json\n{\"industry\": \"software\"}\n```"
)


def test_the_trace_keeps_queries_sources_and_findings():
    response = {"candidates": [{"grounding_metadata": {
        "web_search_queries": ["Acme CEO", "Acme CEO", "Acme funding"],
        "grounding_chunks": [{"web": {"uri": "https://redirect.example/a", "title": "acme.com"}}],
    }}]}
    trace = grounding_trace.build(response, REPLY_TEXT, {"https://redirect.example/a": "https://acme.com/about"})

    assert trace["queries"] == ["Acme CEO", "Acme funding"]
    assert trace["sources"] == [{"url": "https://acme.com/about", "title": "acme.com"}]
    assert trace["findings"][0] == {
        "label": "Industry", "text": "Acme operates in the software industry", "url": "https://acme.com/about"}
    assert trace["findings"][1]["label"] == "Leadership"
    assert len(trace["findings"]) == 2          # nothing from the JSON block


def test_the_trace_is_bounded():
    response = {"candidates": [{"grounding_metadata": {
        "web_search_queries": [f"query {n}" for n in range(500)],
        "grounding_chunks": [{"web": {"uri": f"https://s{n}.example/"}} for n in range(500)],
    }}]}
    text = "\n".join(f"Field: {'x' * 2000} (https://acme.com/{n})" for n in range(500))
    trace = grounding_trace.build(response, text)
    assert len(trace["queries"]) == grounding_trace.MAX_QUERIES
    assert len(trace["sources"]) == grounding_trace.MAX_SOURCES
    assert len(trace["findings"]) == grounding_trace.MAX_FINDINGS
    assert len(trace["findings"][0]["text"]) <= 320


def test_a_stage_stores_its_trace_on_the_company(monkeypatch):
    from google.genai import types

    monkeypatch.setattr(research, "_resolve_grounding_urls", lambda urls, *a, **k: {})
    response = types.GenerateContentResponse.model_validate({"candidates": [{
        "content": {"parts": [{"text": REPLY_TEXT}]},
        "grounding_metadata": {"web_search_queries": ["Acme CEO"]},
    }]})
    company = _company()

    async def run():
        return await research._interpret_response(
            company, "profile", response, run_id=None, replies=[], retry_error=None, attempts_used=1)

    research._apply_stage(company, "profile", ("leadership",), asyncio.run(run()), run_id=None)

    stored = company.research_outcomes[grounding_trace.KEY]["profile"]
    assert stored["queries"] == ["Acme CEO"] and stored["findings"][1]["label"] == "Leadership"


# --- 6. every redirect a reply cites is resolved -------------------------------------------

def test_more_than_twelve_cited_redirects_are_resolved(monkeypatch):
    base = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
    monkeypatch.setattr(research, "_resolve_grounding_redirect",
                        lambda client, url: "https://acme.com/" + url.rsplit("/", 1)[1])
    research._GROUNDING_REDIRECT_CACHE.clear()
    data = {"research_evidence": [{"source_url": f"{base}p{n}"} for n in range(30)]}

    resolved = research._resolve_cited_redirects(data, {})

    research._GROUNDING_REDIRECT_CACHE.clear()
    assert len(resolved) == 30


# --- 7. a failed fetch is not cached for a week --------------------------------------------

@pytest.mark.parametrize("status,survives", [(0, False), (403, False), (404, True), (200, True)])
def test_how_long_a_cached_response_is_reused(status, survives, tmp_path):
    fetcher = http.Fetcher("unit-test", use_cache=True)
    fetcher.cache_dir = tmp_path
    fetcher._write_cache("k", "https://acme.com/careers", status, "")
    assert fetcher._read_cache("k") is not None           # fresh: reused within the run

    two_hours_ago = time.time() - 7200
    os.utime(fetcher._cache_path("k"), (two_hours_ago, two_hours_ago))
    assert (fetcher._read_cache("k") is not None) is survives
    asyncio.run(fetcher._client.aclose())


# --- 8. script and style bodies are not page text ------------------------------------------

def test_scripts_and_styles_are_stripped_from_visible_text():
    body = ('<html><style type="text/css">.a{color:red}</style><body>Hello'
            '<script>var someVeryLongVariableName = 1;</script><svg><path d="M0"/></svg></body></html>')
    assert site_profile._SCRIPTS_AND_STYLES.sub(" ", body).count("someVeryLongVariableName") == 0
    assert " ".join(site_profile._TAGS.sub(" ", site_profile._SCRIPTS_AND_STYLES.sub(" ", body)).split()) == "Hello"


# --- 9. an older request version does not trigger bulk re-research -------------------------

def test_an_older_summary_with_open_gaps_is_still_not_re_researched():
    summary = {"status": "complete_with_gaps", "request_version": "an-older-version",
               "blocking_fields": {"revenue": "x"}, "review_fields": {"funding": "y"}}
    assert research.stored_enrichment_is_terminal(summary, request_version=research.ENRICH_REQUEST_VERSION)
