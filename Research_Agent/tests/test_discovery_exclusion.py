"""The exclusion classifier, the discovery prompts and the grounded-search request.

All offline: stored companies are plain rows, the settled lookup runs on an
in-memory fake, and the Gemini client is a stub that records what it is asked.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from csg import discover
from csg.config import load_config
from csg.discovery import exclusion, web_search
from csg.discovery.base import CompanyCandidate
from csg.discovery.exclusion import (
    EXCLUDED_OUTSIDE, EXCLUDED_REGION, EXCLUDED_SAME_SEARCH, EXCLUDED_SETTLED, EXCLUDED_STATE, FRESH, OWN_RUN, REELIGIBLE,
    ExclusionCounts, ResearchedIndex,
)
from csg.geo_scope import run_scope
from pg_fake import FakeConn

CFG = SimpleNamespace(resolve_region=lambda r: r or "GA", region_states=lambda r: {"GA": {"GA"}}.get(r, set()))


def _hq(state, country=None):
    return {"value": {"state": state, "country": country}, "source": "t"}


ROWS = [
    {"domain": "in-state.com", "name": "In State Works", "region": "Midwest", "hq_state": "GA", "last_checked": "2026-03-01"},
    {"domain": "other-state.com", "name": "Other State Works", "region": "GA", "hq_state": "TX", "last_checked": "2026-02-01"},
    {"domain": "foreign.com", "name": "Foreign Works", "region": "GA", "hq_state": "Ontario",
     "headquarters": _hq("Ontario", "Canada"), "last_checked": "2026-01-01"},
    {"domain": "same-search.com", "name": "Same Search Works", "region": "GA", "hq_state": None, "last_checked": "2026-04-01"},
    {"domain": "other-search.com", "name": "Other Search Works", "region": "East Coast", "hq_state": None},
    {"domain": "no-location.com", "name": "No Location Works", "region": None, "hq_state": None},
    # Found by another region's search, headquartered where this run does not look.
    {"domain": "other-region-tx.com", "name": "Other Region Works", "region": "East Coast", "hq_state": "TX"},
]


def _index(rows=ROWS, region="GA", own=(), legacy=False):
    return ResearchedIndex(rows, run_scope(CFG, region), own, legacy=legacy)


def _decide(index, domain, name=None, conn=None):
    cand = SimpleNamespace(domain=domain, name=name)
    return index.classify(conn or FakeConn(), [cand])[0]


@pytest.mark.parametrize("domain, verdict, unlocated", [
    ("in-state.com", EXCLUDED_STATE, False),
    # Found by this run's own region: researched once for it, wherever its headquarters turned out to be.
    ("other-state.com", EXCLUDED_REGION, False),
    ("foreign.com", EXCLUDED_REGION, False),
    # Found by another region, headquartered outside this run's states: left out before research.
    ("other-region-tx.com", EXCLUDED_OUTSIDE, False),
    ("same-search.com", EXCLUDED_SAME_SEARCH, True),
    ("other-search.com", REELIGIBLE, True),
    ("no-location.com", REELIGIBLE, True),
    ("brand-new.com", FRESH, False),
])
def test_each_stored_location_is_judged_by_its_own_rule(domain, verdict, unlocated):
    decision = _decide(_index(), domain)
    assert decision.verdict == verdict and decision.unlocated is unlocated


def test_domain_variants_are_the_same_company():
    for variant in ("IN-STATE.com", "https://www.in-state.com/careers", "in-state.com:443"):
        assert _decide(_index(), variant).verdict == EXCLUDED_STATE


def test_settled_beats_location_and_applies_in_every_state():
    conn = FakeConn()
    conn.add("qualifications", {"domain": "other-state.com", "run_id": "r1"})
    conn.add("suppression", {"domain": "foreign.com", "reason": "x"})
    conn.tables["companies"] = [{"domain": "no-location.com", "status": "disqualified"}]
    index = _index()
    assert _decide(index, "other-state.com", conn=conn).verdict == EXCLUDED_SETTLED
    assert _decide(index, "foreign.com", conn=conn).verdict == EXCLUDED_SETTLED
    assert _decide(index, "no-location.com", conn=conn).verdict == EXCLUDED_SETTLED
    assert _decide(index, "in-state.com", conn=conn).verdict == EXCLUDED_STATE


def test_a_run_never_excludes_its_own_company():
    assert _decide(_index(own={"in-state.com"}), "in-state.com").verdict == OWN_RUN


def test_the_same_stored_company_is_judged_per_run_region():
    rows = [{"domain": "fl.com", "name": "Sunshine Works", "region": "East Coast", "hq_state": "FL"}]
    cfg = SimpleNamespace(resolve_region=lambda r: r, region_states=lambda r: {
        "Southeast": {"GA", "FL"}, "East Coast": {"NY", "FL"}, "Midwest": {"IL"}}.get(r, set()))
    verdicts = {r: ResearchedIndex(rows, run_scope(cfg, r)).classify(FakeConn(), [SimpleNamespace(domain="fl.com", name=None)])[0].verdict
                for r in ("Southeast", "East Coast", "Midwest", "Atlanta Metro")}
    assert verdicts == {"Southeast": EXCLUDED_STATE, "East Coast": EXCLUDED_STATE,
                        "Midwest": EXCLUDED_OUTSIDE, "Atlanta Metro": REELIGIBLE}   # no known states: no outside


def test_kill_switch_mode_judges_only_by_the_settled_rule():
    index = _index(legacy=True)
    assert _decide(index, "in-state.com").verdict == REELIGIBLE
    assert _decide(index, "same-search.com").verdict == REELIGIBLE
    assert index.prompt_exclusions() == []


# -- names ---------------------------------------------------------------------

def test_a_name_is_honored_only_where_the_same_company_is_plausible():
    index = _index()
    assert index.match("x.io", "In State Works, Inc.").stored.domain == "in-state.com"         # same state
    assert index.match("x.io", "Same Search Works").stored.domain == "same-search.com"         # unlocated
    assert index.match("x.io", "Other State Works").stored.domain == "other-state.com"         # this region's own search
    assert index.match("x.io", "Foreign Works").stored.domain == "foreign.com"                 # this region's own search
    assert index.match("x.io", "Other Region Works") is None                                   # another region, another state
    assert index.match("in-state.com", "Other State Works").matched_by == "domain"             # domain first


def test_short_or_generic_names_never_match():
    index = _index([{"domain": "ab.com", "name": "AB Inc", "region": "GA", "hq_state": "GA"}])
    assert index.match("x.io", "AB") is None


def test_two_stored_companies_with_one_name_make_the_name_ambiguous():
    rows = [{"domain": "a.com", "name": "Summit Systems", "hq_state": "GA"},
            {"domain": "b.com", "name": "Summit Systems LLC", "hq_state": "GA"}]
    assert _index(rows).match("x.io", "Summit Systems") is None
    # ...unless only one of them could be the same company (the other is out of state)
    rows[1]["hq_state"] = "TX"
    assert _index(rows).match("x.io", "Summit Systems").stored.domain == "a.com"


# -- the prompt hint ---------------------------------------------------------------

def test_prompt_hint_lists_only_what_this_run_excludes_most_recent_first():
    names = _index().prompt_exclusions()
    # what this run excludes: its states, its own region's unlocated and elsewhere-headquartered companies
    assert [d for _, d in names] == ["same-search.com", "in-state.com", "other-state.com", "foreign.com"]
    assert names[0] == ("Same Search Works", "same-search.com")
    assert [d for _, d in _index(own={"in-state.com"}).prompt_exclusions()] == [
        "same-search.com", "other-state.com", "foreign.com"]
    assert _index().prompt_exclusions(limit=1) == [("Same Search Works", "same-search.com")]
    assert _index().prompt_exclusions(limit=0) == []


def test_prompt_hint_cap_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_PROMPT_MAX", "1")
    assert len(_index().prompt_exclusions()) == 1
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_PROMPT_MAX", "junk")
    assert exclusion.prompt_exclude_max() == exclusion.DEFAULT_PROMPT_EXCLUDE_MAX


def test_counts_keep_state_matches_and_unlocated_matches_apart():
    index, counts = _index(), ExclusionCounts()
    for domain in ("in-state.com", "same-search.com", "other-search.com", "no-location.com", "other-state.com"):
        counts.add(_decide(index, domain))
    assert counts.as_dict() == {"researched_in_state": 1, "same_search_unlocated": 1, "researched_in_region": 1,
                                "same_company_in_batch": 0, "settled": 0}
    assert counts.unlocated_matches == 2 and counts.excluded == 3


@pytest.mark.parametrize("value, expected", [("", True), ("true", True), ("false", False), ("0", False), ("Off", False)])
def test_kill_switch_reads_the_environment(monkeypatch, value, expected):
    monkeypatch.setenv("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", value)
    assert exclusion.enabled() is (expected or value == "")


def test_the_index_is_loaded_with_one_paged_read_of_companies():
    conn = FakeConn(row_cap=2)
    conn.add("companies", *({"domain": f"c{i}.com", "name": f"Company Number {i}x", "hq_state": "GA"} for i in range(7)))
    index = ResearchedIndex.load(conn, run_scope(CFG, "GA"))
    assert len(index) == 7 and all(t == "companies" for t, _ in conn.selects)


# -- top-up sizing -------------------------------------------------------------------

def test_next_round_asks_for_more_when_few_answers_were_useful():
    assert discover._next_ask(100, 40, returned=50, added=50) == 40
    assert discover._next_ask(100, 40, returned=50, added=10) == discover.DISCOVERY_ASK_CAP
    assert discover._next_ask(100, 3, returned=50, added=50) == 10          # never below a useful batch
    assert discover._next_ask(100, 40, returned=0, added=0) == discover.DISCOVERY_ASK_CAP


# -- prompts ----------------------------------------------------------------------------

ONLY_HERE = (
    " The company's own headquarters must be in Georgia: a branch office, remote staff or a job there does not "
    "count. Give the headquarters as your sources state it, and an empty string when they do not.")
GOLDEN_GA_100 = [
    "List 55 technology companies headquartered in Georgia (Atlanta, Alpharetta, Savannah, Augusta). "
    "Target roughly 30-3000 employees. Prioritise companies that build software and employ an engineering "
    "team working in AI/ML, MLOps, data engineering, platform and security engineering, cybersecurity and "
    "GRC, DevOps. Prefer companies with roughly $10M+ in revenue or meaningful venture funding. "
    "Exclude staffing agencies, recruiting firms, and consultancies." + ONLY_HERE +
    "\n\nReturn ONLY a valid JSON array, no prose: "
    '[{"name": "CompanyName", "domain": "company.com", "headquarters": "City, State", "industry": "..."}]',
    "List 55 companies headquartered in Georgia (Atlanta, Alpharetta, Savannah, Augusta) with open ENGINEERING and "
    "technical roles right now -- software engineers, AI/ML, MLOps, data engineering, platform and security "
    "engineering, cybersecurity and GRC, DevOps -- on their careers page or job board. Roughly 30-3000 "
    "employees. The company must be hiring for technical/engineering positions, not only sales, marketing, "
    "support or other non-technical roles. Exclude staffing agencies, recruiting firms, and job boards." + ONLY_HERE +
    "\n\nReturn ONLY a valid JSON array, no prose: "
    '[{"name": "CompanyName", "domain": "company.com", "headquarters": "City, State", "industry": "..."}]',
]


def test_round_zero_with_nothing_to_exclude_is_the_original_prompt_pair():
    cfg = load_config()
    assert web_search.build_discovery_prompts(cfg, "GA", 100) == GOLDEN_GA_100
    assert web_search.build_discovery_prompts(cfg, "GA", 100, round_index=0, exclude=()) == GOLDEN_GA_100


def test_later_rounds_change_the_question_and_name_the_researched_companies():
    cfg = load_config()
    asked = [web_search.build_discovery_prompts(cfg, "GA", 40, round_index=n)[0] for n in range(1, 10)]
    assert len(set(asked)) == 9 and all(a != GOLDEN_GA_100[0] for a in asked)
    assert "other cities and towns across Georgia" in asked[0]
    assert "Focus specifically on companies working in AI/ML." in asked[1]
    assert "smaller companies" in asked[7] and "larger companies" in asked[8]
    hinted = web_search.build_discovery_prompts(cfg, "GA", 40, round_index=1,
                                                exclude=[("Acme Corp", "acme.com"), ("Beta", "beta.io")])
    for prompt in hinted:
        assert "do not include any of them: Acme Corp (acme.com), Beta (beta.io)." in prompt
        assert prompt.endswith('"industry": "..."}]')


def test_the_focus_sequence_wraps_instead_of_running_out():
    cfg = load_config()
    assert (web_search.build_discovery_prompts(cfg, "GA", 40, round_index=10)
            == web_search.build_discovery_prompts(cfg, "GA", 40, round_index=1))


# -- the grounded-search request is unchanged -------------------------------------------

def _stub_gemini(monkeypatch, answer):
    sent = []

    class Models:
        def generate_content(self, model, contents, config):
            sent.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(text=json.dumps(answer), usage_metadata=None)

    @contextmanager
    def track(*_a, **_k):
        yield SimpleNamespace(set_tokens=lambda **_kw: None, record_response_meta=lambda *_a, **_kw: None, token_details=None)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda key: SimpleNamespace(models=Models()))
    monkeypatch.setattr(web_search, "generate_content", lambda request, **_kw: request())
    monkeypatch.setattr(web_search, "track", track)
    monkeypatch.setattr(web_search.asyncio, "sleep", no_sleep)
    return sent


def test_every_round_still_uses_google_search_grounding_and_the_same_model(monkeypatch):
    sent = _stub_gemini(monkeypatch, [{"name": "Acme", "domain": "acme.com"}])
    provider = web_search.WebSearchProvider(fetcher=None, api_key="test-key", cfg=load_config())
    first = asyncio.run(provider.discover("GA", 40))
    later = asyncio.run(provider.discover("GA", 20, round_index=2, exclude=[("Old", "old.com")]))

    assert [c.domain for c in first] == [c.domain for c in later] == ["acme.com"]
    assert len(sent) == 4                                           # two queries a round, as before
    assert {json.dumps(s["config"], sort_keys=True) for s in sent} == {
        json.dumps({"temperature": 0.3, "tools": [{"google_search": {}}]}, sort_keys=True)}
    assert {s["model"] for s in sent} == {web_search._GEMINI_MODEL}
    assert "do not include any of them: Old (old.com)" in sent[2]["contents"]
    assert "do not include" not in sent[0]["contents"]


# -- the loop driving the real provider -------------------------------------------------------

def test_exclusion_is_on_unless_the_variable_says_otherwise(monkeypatch):
    monkeypatch.delenv("RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED", raising=False)
    assert exclusion.enabled() is True


def test_the_top_up_loop_drives_the_real_provider_through_two_rounds(monkeypatch):
    """Round numbers and the researched-company hint reach the real prompt builder, and
    the request each round sends to Gemini is the same grounded-search request."""
    answers = {
        0: [{"name": "Old Co", "domain": "old.com"}, {"name": "New One", "domain": "new1.com"}],
        1: [{"name": "New Two", "domain": "new2.com"}, {"name": "New Three", "domain": "new3.com"}],
    }
    sent = []

    class Models:
        def generate_content(self, model, contents, config):
            sent.append({"contents": contents, "config": config})
            round_of_call = (len(sent) - 1) // 2                     # two queries per round
            return SimpleNamespace(text=json.dumps(answers.get(round_of_call, [])), usage_metadata=None)

    @contextmanager
    def track(*_a, **_k):
        yield SimpleNamespace(set_tokens=lambda **_kw: None, record_response_meta=lambda *_a, **_kw: None, token_details=None)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda key: SimpleNamespace(models=Models()))
    monkeypatch.setattr(web_search, "generate_content", lambda request, **_kw: request())
    monkeypatch.setattr(web_search, "track", track)
    monkeypatch.setattr(web_search.asyncio, "sleep", no_sleep)

    cfg = load_config()
    conn = FakeConn()
    conn.add("companies", {"domain": "old.com", "name": "Old Co", "region": "GA", "hq_state": "GA",
                           "last_checked": "2026-01-01"})
    provider = web_search.WebSearchProvider(fetcher=None, api_key="test-key", cfg=cfg)
    stats = discover.DiscoveryStats(region="GA", run_id="r1")

    found = asyncio.run(discover._discover_candidates(
        provider, conn, cfg, "GA", 3, "r1", stats, None, None, None, None))

    assert [c.domain for c in found] == ["new1.com", "new2.com", "new3.com"]
    assert stats.discovery_stop_reason == "target_reached" and stats.discovery_rounds == 2
    assert stats.excluded_before_discovery["researched_in_state"] == 1
    round0, round1 = sent[:2], sent[2:4]
    assert all("Old Co (old.com)" in s["contents"] for s in round0 + round1)     # stored hint from the start
    assert all("New One (new1.com)" in s["contents"] for s in round1)            # and this run's own find
    assert not any("other cities and towns" in s["contents"] for s in round0)
    assert all("other cities and towns" in s["contents"] for s in round1)
    assert len({json.dumps(s["config"], sort_keys=True) for s in sent}) == 1
    assert sent[0]["config"]["tools"] == [{"google_search": {}}]


def test_progress_fires_before_the_grounded_search_so_the_ui_is_not_stuck_at_zero(monkeypatch):
    """Regression: the dashboard sat at 0% during a long Gemini discovery round
    because the only progress update was emitted AFTER provider.discover()
    returned. Now a `discover`-stage progress event is emitted BEFORE each
    grounded-search call, so the job row (and the UI) shows the stage is active.

    The event's `done` is the REAL count of eligible companies found so far
    (0 on the first round), never a fabricated figure, and the post-round
    report still fires after the call returns."""
    _stub_gemini(monkeypatch, [{"name": "Acme", "domain": "acme.com"}])

    cfg = load_config()
    conn = FakeConn()
    provider = web_search.WebSearchProvider(fetcher=None, api_key="test-key", cfg=cfg)

    # One shared, ordered log of what happened and when.
    events: list[tuple] = []

    real_discover = provider.discover

    async def recording_discover(*args, **kwargs):
        events.append(("discover_called",))
        return await real_discover(*args, **kwargs)

    monkeypatch.setattr(provider, "discover", recording_discover)

    def on_progress(stage, done, total, detail):
        events.append(("progress", stage, done, total, detail))

    stats = discover.DiscoveryStats(region="GA", run_id="r1")
    asyncio.run(discover._discover_candidates(
        provider, conn, cfg, "GA", 3, "r1", stats, on_progress, None, None, None))

    # The grounded-search call happened at least once...
    assert ("discover_called",) in events
    first_discover = events.index(("discover_called",))

    # ...and a `discover`-stage progress event was emitted BEFORE it.
    pre = [e for e in events[:first_discover] if e[0] == "progress" and e[1] == "discover"]
    assert pre, "no discover-stage progress was emitted before provider.discover() ran"

    # The progress emitted before the first search reports done=0 (nothing found
    # yet) against the real target -- a real count, not a fabricated percentage.
    before_first = pre[-1]
    assert before_first[2] == 0          # done
    assert before_first[3] == 3          # total == the run's company target (limit)

    # The post-round report (_report) still fires AFTER the search returns, so
    # the round's actual result is recorded too.
    after = [e for e in events[first_discover + 1:] if e[0] == "progress" and e[1] == "discover"]
    assert after, "the post-discovery _report() progress event is missing"
    # No progress event ever fabricates a count: 0 <= done <= total throughout.
    for e in [x for x in events if x[0] == "progress"]:
        assert 0 <= e[2] <= e[3]
