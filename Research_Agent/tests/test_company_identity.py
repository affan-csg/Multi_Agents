"""One company is researched once: the same identity rule before research, after it and against what is stored.

Offline. Covers the identity registry, alias-aware matching of stored companies, the strict
same-region exclusion (and what it must leave alone), a duplicate inside one discovery batch,
and a second record of one company that only research reveals.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from csg import discover
from csg.discovery import exclusion, identity
from csg.discovery.base import CompanyCandidate
from csg.discovery.exclusion import (
    EXCLUDED_OUTSIDE, EXCLUDED_REGION, EXCLUDED_SAME_SEARCH, EXCLUDED_SETTLED, EXCLUDED_STATE, FRESH, REELIGIBLE, ResearchedIndex,
)
from csg.geo_scope import row_location, run_scope
from csg.models import Company
from pg_fake import FakeConn
from test_dedupe import _Env, _seed


# --- the identity registry --------------------------------------------------------------------

def test_the_same_domain_in_any_spelling_is_one_record_not_a_duplicate_of_itself():
    registry = identity.IdentityRegistry()
    assert registry.claim("https://www.Acme.com/careers", "Acme Works") is None
    assert registry.claim("acme.com", "Acme Works") is None           # the same record again
    assert registry.check("acme.io", "Acme Works") == identity.SameCompany("acme.com", identity.BY_NAME)


def test_a_proven_alias_makes_two_domains_one_company_in_both_directions():
    registry = identity.IdentityRegistry()
    registry.hold("abnormalsecurity.com", "Abnormal Security", aliases=["abnormal.ai"])
    assert registry.check("abnormal.ai", "A Different Label") == identity.SameCompany("abnormalsecurity.com", identity.BY_ALIAS)
    other = identity.IdentityRegistry()
    other.hold("abnormal.ai", "Abnormal AI")
    assert other.check("abnormalsecurity.com", "Abnormal Security", aliases=["abnormal.ai"]) == \
        identity.SameCompany("abnormal.ai", identity.BY_ALIAS)


def test_a_shared_name_or_legal_name_is_one_company_but_only_for_names_long_enough_to_mean_something():
    registry = identity.IdentityRegistry()
    registry.hold("abnormalsecurity.com", "Abnormal Security")
    assert registry.check("abnormal.ai", "Abnormal Security, Inc.") == identity.SameCompany("abnormalsecurity.com", identity.BY_NAME)
    registry.hold("globex.com", "Globex", legal_name="Globex Holdings LLC")
    assert registry.check("globex.io", "Unrelated", legal_name="Globex Holdings, LLC") is not None
    short = identity.IdentityRegistry()
    short.hold("ab.com", "AB Inc")
    assert short.check("other.com", "AB") is None                       # too short to identify a company


def test_different_companies_and_the_same_record_again_are_not_duplicates():
    registry = identity.IdentityRegistry()
    assert registry.claim("alpha.com", "Alpha Works") is None
    assert registry.claim("bravo.com", "Bravo Works") is None
    assert registry.claim("alpha.com", "Alpha Works") is None            # the same record is not its own duplicate
    assert registry.check("charlie.com", "Alpha Labs") is None           # a different name is a different company


def test_researched_identity_reads_stored_values_only():
    company = Company(domain="abnormalsecurity.com", name="Abnormal Security", research_outcomes={
        "legal_name": {"status": "accepted_and_mapped", "value": "Abnormal AI, Inc."},
        "_identity": {"aliases": ["Abnormal.ai"]}})
    assert identity.researched_identity(company) == {
        "name": "Abnormal Security", "legal_name": "Abnormal AI, Inc.", "aliases": ["abnormal.ai"]}
    rejected = Company(domain="x.com", name="X Works", research_outcomes={
        "legal_name": {"status": "searched_but_not_found", "value": "Not A Name"}})
    assert identity.researched_identity(rejected)["legal_name"] is None


# --- stored companies and their aliases -------------------------------------------------------

CFG = SimpleNamespace(resolve_region=lambda r: (r or "GA").strip(), region_states=lambda r: {
    "West Coast": {"CA", "WA", "OR"}, "GA": {"GA"}}.get(r, set()))


def _index(rows, region="West Coast", own=()):
    return ResearchedIndex(rows, run_scope(CFG, region), own)


def _decide(index, domain, name=None, conn=None):
    return index.classify(conn or FakeConn(), [SimpleNamespace(domain=domain, name=name)])[0]


ABNORMAL = [
    {"domain": "abnormalsecurity.com", "name": "Abnormal Security", "region": "West Coast", "hq_state": "NV",
     "identity": {"aliases": ["abnormal.ai"]}},
    {"domain": "abnormal.ai", "name": "Abnormal Security", "region": "West Coast", "hq_state": "NV",
     "identity": {"aliases": []}},
]


def test_a_stored_company_is_matched_by_a_domain_it_is_proven_to_own():
    index = _index([ABNORMAL[0]])                                       # only the old domain is stored
    decision = _decide(index, "abnormal.ai", "A New Label")
    assert decision.domain == "abnormalsecurity.com" and decision.matched_by == "alias"
    assert decision.verdict == EXCLUDED_REGION                          # found by this region's search before


def test_two_stored_companies_that_are_aliases_of_each_other_do_not_make_their_name_ambiguous():
    index = _index(ABNORMAL)
    third = _decide(index, "abnormal-security.io", "Abnormal Security")
    assert third.matched_by == "name" and third.verdict == EXCLUDED_REGION
    unrelated = _index([{"domain": "a.com", "name": "Summit Systems", "region": "West Coast", "hq_state": "CA"},
                        {"domain": "b.com", "name": "Summit Systems LLC", "region": "West Coast", "hq_state": "CA"}])
    assert unrelated.match("x.io", "Summit Systems") is None            # genuinely ambiguous: still no match


def test_a_company_settled_under_an_alias_is_settled_under_every_domain_it_has():
    conn = FakeConn()
    conn.add("qualifications", {"domain": "abnormalsecurity.com", "run_id": "r1"})
    index = _index(ABNORMAL)
    assert _decide(index, "abnormal.ai", conn=conn).verdict == EXCLUDED_SETTLED


def test_aliases_are_read_from_the_projected_identity_or_from_a_whole_row():
    whole = {"domain": "abnormalsecurity.com", "name": "Abnormal Security", "region": "West Coast",
             "research_outcomes": {"_identity": {"aliases": ["abnormal.ai"]}}}
    assert _decide(_index([whole]), "abnormal.ai").matched_by == "alias"
    assert _decide(_index([{**whole, "research_outcomes": None}]), "abnormal.ai").verdict == FRESH


def test_the_index_asks_for_aliases_but_still_loads_without_them(monkeypatch):
    conn = FakeConn()
    conn.add("companies", {"domain": "a.com", "name": "Alpha Works", "region": "West Coast", "hq_state": "CA"})
    ResearchedIndex.load(conn, run_scope(CFG, "West Coast"))
    assert "identity:research_outcomes->_identity" in conn.selects[0][1]["select"]

    class Refusing(FakeConn):
        def select(self, table, select="*", **kw):
            if "->" in select:
                raise exclusion.db.SupabaseError("projection refused")
            return super().select(table, select=select, **kw)

    refusing = Refusing()
    refusing.add("companies", {"domain": "a.com", "name": "Alpha Works", "region": "West Coast", "hq_state": "CA"})
    assert len(ResearchedIndex.load(refusing, run_scope(CFG, "West Coast"))) == 1     # no aliases, never no index


# --- strict same-region exclusion --------------------------------------------------------------

REGION_ROWS = [
    {"domain": "in-state.com", "name": "In State Works", "region": "West Coast", "hq_state": "CA"},
    {"domain": "ny-hq.com", "name": "New York Works", "region": "West Coast", "hq_state": "NY"},          # found here, HQ elsewhere
    {"domain": "uk-hq.com", "name": "London Works", "region": "West Coast", "hq_state": "England",
     "headquarters": {"value": {"state": "England", "country": "United Kingdom"}}},
    {"domain": "no-state.com", "name": "Nowhere Works", "region": "West Coast", "hq_state": None},       # found here, no state
    {"domain": "east.com", "name": "East Works", "region": "East Coast", "hq_state": "NY"},
    {"domain": "east-ca.com", "name": "East But CA Works", "region": "East Coast", "hq_state": "CA"},
    {"domain": "unknown-region.com", "name": "Unknown Region Works", "region": None, "hq_state": None},
    {"domain": "unknown-region-ca.com", "name": "Unknown Region CA Works", "region": None, "hq_state": "CA"},
]


@pytest.mark.parametrize("domain, verdict", [
    ("in-state.com", EXCLUDED_STATE),             # HQ in the run's states
    ("ny-hq.com", EXCLUDED_REGION),               # this region's search found it: HQ elsewhere does not matter
    ("uk-hq.com", EXCLUDED_REGION),               # ... nor an HQ outside the US
    ("no-state.com", EXCLUDED_SAME_SEARCH),       # ... nor an unknown one
    ("east.com", EXCLUDED_OUTSIDE),               # another region's company, HQ not here: this run never needs it
    ("east-ca.com", EXCLUDED_STATE),              # another region's company that is headquartered here: already researched here
    ("unknown-region.com", REELIGIBLE),           # no stored region and no state: nothing can be claimed
    ("unknown-region-ca.com", EXCLUDED_STATE),    # no stored region, but a stated state this run covers
    ("brand-new.com", FRESH),
])
def test_every_company_this_region_already_researched_is_left_out_and_other_regions_stay_free(domain, verdict):
    assert _decide(_index(REGION_ROWS), domain).verdict == verdict


def test_the_stored_region_is_compared_the_way_the_run_names_its_own():
    rows = [{"domain": "x.com", "name": "X Works", "region": "  west coast ", "hq_state": "NY"}]
    cfg = SimpleNamespace(resolve_region=lambda r: {"west coast": "West Coast"}.get((r or "").strip().lower(), (r or "").strip()),
                          region_states=lambda r: {"CA"} if r == "West Coast" else set())
    assert _decide(ResearchedIndex(rows, run_scope(cfg, "West Coast")), "x.com").verdict == EXCLUDED_REGION
    assert _decide(ResearchedIndex(rows, run_scope(cfg, "East Coast")), "x.com").verdict == REELIGIBLE


def test_a_region_that_names_one_state_works_the_same_way():
    rows = [{"domain": "tx.com", "name": "Lone Star Works", "region": "GA", "hq_state": "TX"}]
    assert _decide(ResearchedIndex(rows, run_scope(CFG, "GA")), "tx.com").verdict == EXCLUDED_REGION


def test_the_run_never_excludes_its_own_company_even_when_its_region_matches():
    index = _index(REGION_ROWS, own={"ny-hq.com"})
    assert _decide(index, "ny-hq.com").verdict == exclusion.OWN_RUN


def test_the_prompt_hint_names_what_the_region_will_not_research_again():
    names = [d for _, d in _index(REGION_ROWS).prompt_exclusions()]
    assert {"in-state.com", "ny-hq.com", "uk-hq.com", "no-state.com", "east-ca.com", "unknown-region-ca.com"} <= set(names)
    assert "east.com" not in names and "unknown-region.com" not in names


def test_a_name_match_follows_the_same_region_rule():
    index = _index(REGION_ROWS)
    assert index.match("x.io", "New York Works").stored.domain == "ny-hq.com"      # this region's own company
    assert index.match("x.io", "East Works") is None                                # another region's, HQ not here


def test_the_region_check_sees_a_row_with_no_region_as_saying_nothing():
    assert row_location({"region": None, "hq_state": None}).region == ""
    assert not run_scope(CFG, "West Coast").same_region(row_location({"region": None, "hq_state": "NY"}))


# --- through run_discovery -------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch, FakeConn())


@pytest.mark.usefixtures("lineage_ok")
def test_a_second_run_of_the_same_region_researches_nothing_it_already_researched(env):
    env.region_states = {"West Coast": {"CA", "WA"}}
    _seed(env, "ny-hq.com", "New York Works", hq_state="NY", region="West Coast")
    _seed(env, "nowhere.com", "Nowhere Works", hq_state=None, region="West Coast")
    _seed(env, "east.com", "East Works", hq_state=None, region="East Coast")
    env.found = [("ny-hq.com", "New York Works"), ("nowhere.com", "Nowhere Works"), ("east.com", "East Works"),
                 ("new.com", "Brand New Works")]
    stats = env.run("disc-west", region="West Coast", limit=2)

    assert "new.com" in env.enriched and not {"ny-hq.com", "nowhere.com"} & set(env.enriched)   # never researched again
    assert stats.excluded_before_discovery["researched_in_region"] == 1
    assert stats.excluded_before_discovery["same_search_unlocated"] == 1
    assert stats.reeligible == 1                                        # the other region's company, reused
    assert sorted(env.pipeline_domains[-1]) == ["east.com", "new.com"]


# --- one company twice in one batch ------------------------------------------------------------

def test_two_domains_that_come_back_under_one_name_are_researched_once(env):
    env.found = [("abnormalsecurity.com", "Abnormal Security"), ("abnormal.ai", "Abnormal Security"),
                 ("other.com", "Other Works")]
    stats = env.run("disc-batch", limit=3)

    assert sorted(env.enriched) == ["abnormalsecurity.com", "other.com"]     # the second domain cost nothing
    assert stats.excluded_before_discovery["same_company_in_batch"] == 1
    assert sorted(env.pipeline_domains[-1]) == ["abnormalsecurity.com", "other.com"]
    # ...and it is named in later rounds' prompts so the search stops returning it
    assert ("Abnormal Security", "abnormal.ai") in [tuple(x) for call in env.provider_calls[1:] for x in call["exclude"]]


def test_the_company_the_batch_already_holds_is_not_taken_from_the_target_twice(env):
    env.rounds = [[("abnormalsecurity.com", "Abnormal Security"), ("abnormal.ai", "Abnormal Security")],
                  [("third.com", "Third Works")]]
    stats = env.run("disc-batch-2", limit=2)
    assert sorted(env.enriched) == ["abnormalsecurity.com", "third.com"] and stats.eligible_found == 2
    assert stats.discovery_stop_reason == "target_reached"


# --- a second record that only research reveals --------------------------------------------------

def _enriching(env, monkeypatch, aliases=None, legal=None):
    """Research that records who each company is, as the real one does."""
    async def enrich(company):
        env.enriched.append(company.domain)
        company.research_outcomes = {
            "_summary": {"status": "complete", "missing_fields": {}, "blocking_fields": {}},
            "_identity": {"aliases": list((aliases or {}).get(company.domain, [])), "rule": 2, "checked_at": "t"},
        }
        if legal and company.domain in legal:
            company.research_outcomes["legal_name"] = {"status": "accepted_and_mapped", "value": legal[company.domain]}
    monkeypatch.setattr(discover, "enrich_company_firmographics", enrich)


def test_a_rebrand_found_under_two_different_names_is_scored_once(env, monkeypatch):
    _enriching(env, monkeypatch, aliases={"abnormalsecurity.com": ["abnormal.ai"]})
    env.found = [("abnormalsecurity.com", "Abnormal Security"), ("abnormal.ai", "Abnormal AI")]
    stats = env.run("disc-rebrand", limit=2)

    assert env.pipeline_domains[-1] == ["abnormalsecurity.com"]
    assert stats.same_company_in_batch == 1 and stats.eligible_found == 1
    dropped = next(o for o in stats.company_outcomes if o.get("reason") == "same_company_in_batch")
    assert dropped["domain"] == "abnormal.ai" and dropped["duplicate_of"] == "abnormalsecurity.com"
    assert dropped["outcome"] == "duplicate" and dropped["matched_by"] == "alias"
    assert [c["domain"] for c in env.companies] == ["abnormalsecurity.com"]          # never stored twice


def test_the_same_legal_entity_under_two_names_is_scored_once(env, monkeypatch):
    _enriching(env, monkeypatch, legal={"a-labs.com": "Alpha Holdings, Inc.", "alpha-works.com": "Alpha Holdings Inc"})
    env.found = [("a-labs.com", "A Labs"), ("alpha-works.com", "Alpha Works")]
    stats = env.run("disc-legal", limit=2)
    assert env.pipeline_domains[-1] == ["a-labs.com"] and stats.same_company_in_batch == 1


def test_a_record_whose_proven_alias_is_a_company_this_run_excludes_is_that_company(env, monkeypatch):
    env.region_states = {"GA": {"GA"}}
    _seed(env, "old-name.com", "Old Name Works", hq_state="GA")
    _enriching(env, monkeypatch, aliases={"new-name.com": ["old-name.com"]})
    env.found = [("new-name.com", "New Name Works")]
    stats = env.run("disc-alias-stored", region="GA", limit=1)

    assert env.pipeline_domains == []                                   # nothing left to score
    assert stats.duplicates_existing == 1 and stats.existing_matches == [{"domain": "old-name.com", "matched_by": "alias"}]
    assert [c["domain"] for c in env.companies] == ["old-name.com"]
    outcome = next(o for o in stats.company_outcomes if o.get("outcome") == "duplicate")
    assert outcome["domain"] == "old-name.com" and outcome["reason"] == "researched_in_state"


def test_the_record_already_scored_under_this_run_is_the_one_kept(env, monkeypatch):
    _enriching(env, monkeypatch, aliases={"abnormalsecurity.com": ["abnormal.ai"]})
    env.conn.upsert("scores", [{"domain": "abnormal.ai", "run_id": "disc-keep", "score": 70.0, "tier": "B",
                                "scored_at": "2026-12-13T20:00:00"}], on_conflict="domain,run_id")
    env.found = [("abnormalsecurity.com", "Abnormal Security"), ("abnormal.ai", "Abnormal AI")]
    env.run("disc-keep", limit=2)
    assert env.pipeline_domains[-1] == ["abnormal.ai"]                  # it was scored first: it stays the one


def test_pairs_of_one_company_are_judged_the_same_way_in_any_order():
    def pair(domain, aliases=()):
        company = Company(domain=domain, name=domain.split(".")[0].title(),
                          research_outcomes={"_identity": {"aliases": list(aliases)}})
        return CompanyCandidate(domain=domain, name=company.name, source="t", discovered_at=datetime.now()), company

    for pairs in ([pair("a.com", ["b.com"]), pair("b.com")], [pair("b.com"), pair("a.com", ["b.com"])]):
        kept, dropped = discover._same_company_in_pairs(pairs, set())
        assert len(kept) == 1 and len(dropped) == 1
        assert {kept[0][1].domain, dropped[0]["domain"]} == {"a.com", "b.com"}
