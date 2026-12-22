"""Tier A, B and C companies are eligible for Outreach; Tier D never is, whatever its score.

The shipped config used to cut the import at ``min_score: 50`` and the qualified tiers at A/B, so a Tier C
company (Research scores it from 35 up) was dropped before any selection was looked at. These tests run the REAL
shipped ``outreach.yaml`` (the score cutoff is not neutralised, as other tests do) and pin:

* the cutoff is 34 and the tiers are A/B/C;
* the tier Research assigned decides, not the score: a Tier D with a score above the cutoff is still refused, and
  asking for Tier D by name changes nothing;
* Research's own selection still decides who is imported (a Tier C company it did not select stays out);
* an import, a campaign and "Add prospects" take Tier C and put it in Manual Review, never Pending, never sent.

Invented data, no network, no model.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from outreach import api, db, ingest
from outreach.config import ELIGIBLE_TIERS, eligible_tiers, load_config
from outreach.models import Campaign, ImportedProspect
from outreach.research_client import ResearchClient

RUN = "run-ga"

# domain -> (tier, score). Tier C runs from Research's own threshold (35) down to its first real score here (36.5);
# "d-edge" is a Tier D whose score is above the cutoff, which only the tier check can refuse.
RUN_ROWS = {
    "a1.com": ("A", 91.0), "b1.com": ("B", 62.0), "c-high.com": ("C", 49.9), "c-low.com": ("C", 36.5),
    "d-edge.com": ("D", 34.5), "d1.com": ("D", 12.0),
}


def _detail(domain, tier, score):
    return {"company": {"domain": domain, "name": domain}, "score": {"tier": tier, "score": score}, "contacts": [],
            "outreach_ready": False,
            "handoff": {"ready": True, "advanced": True, "reasons": [], "advisories": [], "review_required": False}}


class _Research(ResearchClient):
    """The client's real selection over canned Research answers; ``companies`` filters like Research's own route."""

    def __init__(self, selection):
        self.selection = selection
        self.min_scores: list = []
        self.asked: list[str] = []

    def close(self):
        pass

    def advancement(self, run_id):
        return {"recorded": True, "domains": self.selection}

    def companies(self, run_id, *, min_score=None, **kwargs):
        self.min_scores.append(min_score)
        return [{"domain": d, "tier": t, "score": s, "name": d} for d, (t, s) in RUN_ROWS.items()
                if min_score is None or s >= min_score]

    def company_detail(self, run_id, domain):
        self.asked.append(domain)
        return _detail(domain, *RUN_ROWS[domain])


@pytest.fixture
def world(conn, monkeypatch):
    drafted: list[str] = []
    research = _Research(selection=list(RUN_ROWS))          # Research selected all of them
    monkeypatch.setattr(ingest, "ResearchClient", lambda cfg: research)
    monkeypatch.setattr(ingest, "draft_message", lambda cfg, p, **k: (
        drafted.append(p.research_domain), SimpleNamespace(subject="s", body="b", personalized_from="research_data"))[1])
    cfg = load_config()                                      # the shipped outreach.yaml, min_score included
    return SimpleNamespace(conn=conn, cfg=cfg, research=research, drafted=drafted)


# --- the shipped configuration ----------------------------------------------------------------------------

def test_the_shipped_config_takes_tier_a_b_and_c_down_to_a_score_of_34():
    cfg = load_config()
    assert cfg.selection["min_score"] == 34
    assert cfg.selection["tiers"] == ["A", "B", "C"]
    assert cfg.qualified_tiers == ["A", "B", "C"]
    assert ELIGIBLE_TIERS == ("A", "B", "C")


@pytest.mark.parametrize("asked,expected", [
    (["A", "B"], ["A", "B"]),
    (["c", "b", "a"], ["A", "B", "C"]),                       # case and order do not matter
    (["A", "B", "C", "D"], ["A", "B", "C"]),                  # Tier D is dropped, not an error
    (["D"], []),                                              # nothing eligible: nothing admitted, no default
    ([], []), (None, []),
    (["E", "X", ""], []),
])
def test_eligible_tiers_never_lets_tier_d_or_an_unknown_tier_through(asked, expected):
    assert eligible_tiers(asked) == expected


def test_a_config_that_lists_tier_d_still_never_takes_it():
    cfg = load_config()
    cfg.raw["research"] = {**cfg.raw["research"], "qualified_tiers": ["A", "B", "C", "D"]}
    assert cfg.qualified_tiers == ["A", "B", "C"]


def test_the_import_request_defaults_to_the_configured_tiers_not_a_fixed_pair():
    assert api.ImportRequest(run_id="r").tiers is None
    assert api.ImportRequest(run_id="r", tiers=["A"]).tiers == ["A"]


# --- the import ----------------------------------------------------------------------------------------------

def test_an_import_with_the_shipped_defaults_takes_tier_c_and_the_cutoff_is_34(world):
    imported, excluded, blocked, _ = ingest.import_prospects_detailed(world.conn, world.cfg, RUN)

    assert world.research.min_scores == [34]                  # the cutoff that is sent to Research
    assert sorted(p.research_domain for p in imported) == ["a1.com", "b1.com", "c-high.com", "c-low.com"]
    assert {p.tier for p in imported} == {"A", "B", "C"}
    assert excluded == [] and blocked == []


def test_tier_d_is_never_imported_even_with_a_score_above_the_cutoff_and_even_when_asked_for_by_name(world):
    # d-edge scores 34.5: above 34, so the score alone would let it through. Its tier does not.
    for tiers in (None, ["A", "B", "C"], ["A", "B", "C", "D"], ["D"]):
        imported, _, _, _ = ingest.import_prospects_detailed(world.conn, world.cfg, RUN, tiers=tiers)
        assert not {"d-edge.com", "d1.com"} & {p.research_domain for p in imported}, tiers
    assert "d-edge.com" not in world.research.asked and "d1.com" not in world.research.asked
    assert {p.research_domain for p in db.list_prospects(world.conn)} == {"a1.com", "b1.com", "c-high.com", "c-low.com"}


def test_a_score_below_the_cutoff_is_still_refused_whatever_the_tier(world):
    world.research.selection = ["c-low.com"]
    imported, _, _, _ = ingest.import_prospects_detailed(world.conn, world.cfg, RUN, min_score=40)
    assert imported == []                                      # an explicit, higher cutoff still applies


def test_researchs_selection_still_decides_a_tier_c_company_it_did_not_select_stays_out(world):
    world.research.selection = ["a1.com", "c-high.com"]
    imported, _, blocked, _ = ingest.import_prospects_detailed(world.conn, world.cfg, RUN)

    assert sorted(p.research_domain for p in imported) == ["a1.com", "c-high.com"]
    assert {b["domain"] for b in blocked} == {"b1.com", "c-low.com"}      # reported as outside the selection
    assert all(b["reason"] == "outside_top_n" for b in blocked)


# --- the campaign ------------------------------------------------------------------------------------------------

def test_a_campaign_takes_tier_c_and_every_item_waits_in_manual_review(world):
    ingest.import_prospects(world.conn, world.cfg, RUN)

    campaign, _ = ingest.create_campaign_from_prospects(world.conn, world.cfg, research_run_id=RUN)

    items = db.list_items(world.conn, campaign_id=campaign.campaign_id)
    assert sorted(i.research_domain for i in items) == ["a1.com", "b1.com", "c-high.com", "c-low.com"]
    assert {i.stage for i in items} == {"needs_review"}        # nothing is Pending, nothing is approved
    assert campaign.selection["tiers"] == ["A", "B", "C"] and campaign.selection["min_score"] == 34
    assert sorted(world.drafted) == ["a1.com", "b1.com", "c-high.com", "c-low.com"]


def test_a_campaign_can_never_hold_a_tier_d_prospect_even_one_cached_by_other_means(world):
    db.upsert_prospect(world.conn, ImportedProspect(
        research_domain="d-cached.com", research_run_id=RUN, research_run_ids=[RUN], name="d", tier="D", score=34.9,
        raw_prospect={"handoff": {"ready": True, "advanced": True}}))

    with pytest.raises(ValueError, match="no eligible cached prospects"):
        ingest.create_campaign_from_prospects(world.conn, world.cfg, research_run_id=RUN, tiers=["A", "B", "C", "D"])
    assert db.list_items(world.conn) == []


# --- "Add prospects" ---------------------------------------------------------------------------------------------

def _cached(domain, tier, score, advanced=True):
    return ImportedProspect(
        research_domain=domain, research_run_id=RUN, research_run_ids=[RUN], name=domain, tier=tier, score=score,
        raw_prospect={**({"handoff": {"ready": True, "advanced": True}} if advanced else {})})


def test_add_prospects_with_no_tiers_given_takes_tier_c_and_refuses_tier_d_with_a_reason(world):
    db.create_campaign(world.conn, Campaign(campaign_id="camp-1", name="Existing", research_run_id=RUN))
    for args in (("c-low.com", "C", 36.5), ("d-edge.com", "D", 34.5), ("c-unselected.com", "C", 40.0, False)):
        db.upsert_prospect(world.conn, _cached(*args))

    report = ingest.add_prospects_to_campaign(
        world.conn, world.cfg, "camp-1", domains=["c-low.com", "d-edge.com", "c-unselected.com"])

    assert [r["domain"] for r in report["added"]] == ["c-low.com"]
    reasons = {r["domain"]: r["reason"] for r in report["not_eligible"]}
    assert reasons == {"d-edge.com": ingest.TIER_NOT_QUALIFIED, "c-unselected.com": ingest.NOT_ADVANCED}
    items = {i.research_domain: i for i in db.list_items(world.conn, campaign_id="camp-1")}
    assert set(items) == {"c-low.com"} and items["c-low.com"].stage == "needs_review"
    assert "d-edge.com" not in world.drafted


def test_tier_d_stays_refused_when_the_caller_names_it_in_the_request(world):
    db.create_campaign(world.conn, Campaign(campaign_id="camp-1", name="Existing", research_run_id=RUN))
    db.upsert_prospect(world.conn, _cached("d-edge.com", "D", 34.5))

    report = ingest.add_prospects_to_campaign(world.conn, world.cfg, "camp-1", domains=["d-edge.com"],
                                              tiers=["A", "B", "C", "D"])

    assert report["added"] == [] and [r["domain"] for r in report["not_eligible"]] == ["d-edge.com"]
    assert db.list_items(world.conn, campaign_id="camp-1") == []
