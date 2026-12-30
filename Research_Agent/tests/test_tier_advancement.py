"""The Top-N cap decides which Tier A/B companies advance through the bridge.

A run ranks its Tier A/B companies by score and takes the first N. A selected
company is qualified, gets a contact lookup and is handed to Outreach whether or
not it has a contact email, a qualification, strong evidence, current funding
facts or clean job data; those checks still run and are reported as advisories.
A Tier A/B company beyond the cap does not advance, and Tier C and below keep the
full readiness rule. One recorded selection feeds every stage. Invented data, no
network, no provider call.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from csg import db, discover, handoff, snapshots
from csg.config import load_config
from csg.models import Company, JobPosting

CONTACTS = [{"email": "pat@acme.example", "first_name": "Pat", "last_name": "Lee"}]
QUALIFICATION = {"pain_summary": "x", "recommended_angle": "y"}
CORE = handoff.evidence_strength.CORE_FIELDS
MISSING_LINEAGE = {"lineage": {"status": snapshots.MISSING}}


def _score(tier: str, **extra) -> dict:
    return {"domain": "acme.example", "run_id": "run-78", "tier": tier, "score": 71.8, "metrics": {}, **extra}


def _weak_company(**extra) -> Company:
    """The shape of the Tier A company in the 78-company run: little verified
    research, and what exists rests on outdated or weak sources."""
    return Company(domain="acme.example", name="Acme", **extra)


def _strong_company() -> Company:
    return Company(domain="acme.example", name="Acme", research_outcomes={
        f: {"status": "accepted_and_mapped"} for f in CORE}, research_evidence=[
        {"field": f, "claim": {f: "Acme builds data platforms"}, "source_url": "https://acme.example/about",
         "source_tier": 1, "confidence": "high", "evidence_type": "direct"} for f in CORE])


@pytest.fixture(autouse=True)
def postings(monkeypatch):
    current: list[JobPosting] = []
    monkeypatch.setattr(db, "get_validated_postings", lambda *args, **kwargs: current)
    return current


def _decide(tier="A", company=None, qualification=None, contacts=(), selected=True, **score_extra):
    return handoff.decide(None, run_id="run-78", company=company or _weak_company(),
                          score_row=_score(tier, **score_extra), qualification=qualification,
                          contacts=list(contacts), selected=selected)


def _codes(rows):
    return {r["code"] for r in rows}


# --- the decision ---------------------------------------------------------------

@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_without_a_contact_email_still_advances(tier):
    """No usable address: selection, tier and qualification are not about it, so the company advances to Outreach
    (where it waits in Manual Review as "Contact needed") and the missing contact is only a note."""
    got = _decide(tier)

    assert got.ready is True and got.advanced is True and got.reasons == [] and got.selection == "recorded"
    assert {"not_qualified_in_run", "research_evidence_weak", "no_contact_email"} <= _codes(got.advisories)


@pytest.mark.parametrize("tier", ["A", "B"])
def test_a_missing_contact_does_not_hold_a_selected_company_and_one_found_later_leaves_no_note(tier):
    got = _decide(tier, company=_strong_company(), qualification=QUALIFICATION, contacts=[])
    assert got.ready and got.advanced and got.reasons == [] and _codes(got.advisories) == {"no_contact_email"}
    found = _decide(tier, company=_strong_company(), qualification=QUALIFICATION, contacts=CONTACTS)
    assert found.advanced and found.advisories == []


@pytest.mark.parametrize("contact", [
    {}, {"email": ""}, {"email": None}, {"email": "not-an-address"},
    {"email": "dead@acme.example", "verification": "invalid"},
    {"email": "temp@acme.example", "verification": "disposable"},
])
def test_an_unusable_address_is_the_same_as_none(contact):
    got = _decide("A", company=_strong_company(), qualification=QUALIFICATION, contacts=[contact])
    assert got.ready and got.reasons == [] and _codes(got.advisories) == {"no_contact_email"}


@pytest.mark.parametrize("verification", ["valid", "accept_all", "unknown", None])
def test_an_unverified_address_still_advances_so_a_person_can_approve_it(verification):
    got = _decide("A", company=_strong_company(), qualification=QUALIFICATION,
                  contacts=[{"email": "p@acme.example", "verification": verification}])
    assert got.ready


@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_advances_when_not_qualified(tier):
    got = _decide(tier, company=_strong_company(), qualification=None, contacts=CONTACTS)
    assert got.ready and got.reasons == []
    assert _codes(got.advisories) == {"not_qualified_in_run"}


@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_advances_on_weak_evidence_and_outdated_funding(tier):
    company = _strong_company()
    company.research_evidence = [
        {**e, "source_tier": 4} for e in company.research_evidence]   # nothing authoritative
    got = _decide(tier, company=company, qualification=QUALIFICATION, contacts=CONTACTS)
    assert got.ready and got.reasons == []
    assert "research_evidence_weak" in _codes(got.advisories)


@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_advances_despite_conflicting_job_data_and_menu_text(tier):
    company = _strong_company()
    company.job_discovery_notes = "conflict: research reports open roles but the board is empty"
    company.research_outcomes["services"] = {"status": "accepted_and_mapped", "value": "Solutions; Log in"}
    got = _decide(tier, company=company, qualification=QUALIFICATION, contacts=CONTACTS)
    assert got.ready and got.reasons == []
    assert {"job_data_conflict", "navigation_text_in_research"} <= _codes(got.advisories)


@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_advances_even_when_the_research_was_flagged_incomplete(tier):
    got = _decide(tier, metrics={"research_incomplete": True}, contacts=CONTACTS)
    assert got.ready and got.reasons == []


@pytest.mark.parametrize("tier", ["A", "B"])
def test_tier_ab_beyond_the_cap_does_not_advance(tier):
    """Not selected: the full readiness rule applies, whatever the tier."""
    got = _decide(tier, selected=False)
    assert got.ready is False and got.advanced is False
    assert "not_qualified_in_run" in _codes(got.reasons) and "no_contact_email" not in _codes(got.reasons)
    # Weak research (and a missing contact) stay visible as advisories; they are not what holds the company.
    assert {"research_coverage_low", "research_evidence_weak"} <= _codes(got.advisories)
    assert not {"research_coverage_low", "research_evidence_weak"} & _codes(got.reasons)
    assert _decide(tier, company=_strong_company(), qualification=QUALIFICATION,
                   contacts=CONTACTS, selected=False).ready   # only by passing every check


def test_selection_never_lifts_a_lower_tier_or_a_blocked_score():
    for tier in ("C", "D"):
        assert _decide(tier, selected=True).ready is False
    assert _decide("A", selected=True, disqualified=True).ready is False
    assert _decide("A", selected=True, metrics=MISSING_LINEAGE).ready is False


def test_a_fully_ready_tier_ab_company_carries_no_advisories():
    got = _decide("A", company=_strong_company(), qualification=QUALIFICATION, contacts=CONTACTS)
    assert got.ready and got.reasons == [] and got.advisories == []


@pytest.mark.parametrize("tier", ["C", "D"])
def test_lower_tiers_keep_the_full_readiness_rule(tier):
    got = _decide(tier)
    assert got.ready is False
    assert "not_qualified_in_run" in _codes(got.reasons) and "no_contact_email" not in _codes(got.reasons)
    assert "research_evidence_weak" in _codes(got.advisories) and "research_evidence_weak" not in _codes(got.reasons)
    assert _decide(tier, company=_strong_company(), qualification=QUALIFICATION, contacts=CONTACTS).ready


def test_a_company_the_run_only_matched_does_not_advance_again():
    got = handoff.decide(None, run_id="run-78", company=_weak_company(), score_row=None,
                         qualification=None, contacts=CONTACTS, selected=True)
    assert got.ready is False and "not_scored_in_run" in _codes(got.reasons)


def test_a_disqualified_or_unrecorded_score_is_not_a_tier_ab_classification():
    assert _decide("A", disqualified=True).ready is False
    assert "disqualified" in _codes(_decide("A", disqualified=True).reasons)
    unrecorded = _decide("A", metrics=MISSING_LINEAGE)
    assert unrecorded.ready is False and "score_lineage_missing" in _codes(unrecorded.reasons)


# --- weak research changes the draft's fate, never the advancement -------------------

@pytest.mark.parametrize("tier", ["A", "B"])
def test_weak_research_advances_with_advisories_and_a_review_hold(tier):
    got = _decide(tier, qualification=QUALIFICATION, contacts=CONTACTS)   # thin research
    assert got.ready is True and got.reasons == [] and got.review_required is True
    assert {"research_coverage_low", "research_evidence_weak"} <= _codes(got.advisories)
    assert got.payload()["review_required"] is True and got.payload()["ready"] is True


@pytest.mark.parametrize("tier", ["A", "B"])
def test_strong_research_with_a_contact_needs_no_review(tier):
    got = _decide(tier, company=_strong_company(), qualification=QUALIFICATION, contacts=CONTACTS)
    assert got.ready and got.review_required is False


@pytest.mark.parametrize("tier", ["A", "B"])
def test_a_missing_contact_or_qualification_alone_is_not_weak_research(tier):
    no_contact = _decide(tier, company=_strong_company(), qualification=QUALIFICATION, contacts=[])
    unqualified = _decide(tier, company=_strong_company(), qualification=None, contacts=CONTACTS)
    assert no_contact.ready and unqualified.ready          # neither holds a selected company
    assert no_contact.review_required is False and unqualified.review_required is False


@pytest.mark.parametrize("change", [
    {"job_discovery_notes": "conflict: research reports open roles but the board is empty"},
])
def test_conflicting_job_data_marks_the_decision_for_review(change):
    company = _strong_company()
    for key, value in change.items():
        setattr(company, key, value)
    assert _decide("A", company=company, qualification=QUALIFICATION, contacts=CONTACTS).review_required


def test_a_lower_tier_that_passes_the_gate_carries_no_review_flag():
    got = _decide("C", company=_strong_company(), qualification=QUALIFICATION, contacts=CONTACTS)
    assert got.ready and got.review_required is False


# --- nothing about the research changes --------------------------------------------

def test_advancing_does_not_touch_the_stored_research_or_the_tier():
    company = _weak_company(research_outcomes={"funding": {"status": "accepted_and_mapped", "value": "$5M"}},
                            research_evidence=[{"field": "funding", "claim": {"funding": "$5M"},
                                                "source_url": "https://old.example/2019", "source_tier": 4,
                                                "confidence": "low", "evidence_type": "direct"}])
    before = json.dumps(company.model_dump(mode="json"), sort_keys=True, default=str)
    score = _score("A")
    score_before = json.dumps(score, sort_keys=True)

    got = handoff.decide(None, run_id="run-78", company=company, score_row=score,
                         qualification=None, contacts=[], selected=True)

    assert got.ready       # no address is no reason to hold it; and nothing about the research is rewritten
    assert json.dumps(company.model_dump(mode="json"), sort_keys=True, default=str) == before
    assert json.dumps(score, sort_keys=True) == score_before
    # the weak fact is still reported as weak, never relabelled as verified
    assert "research_evidence_weak" in _codes(got.advisories)


# --- contacts leave with an advancing company --------------------------------------

def test_a_selected_company_with_no_contact_is_released_with_nothing_to_hand_over():
    released = handoff.release(None, run_id="run-78", company=_strong_company(), score_row=_score("B"),
                               qualification=QUALIFICATION, contacts=[], selected=True)
    assert released.decision.ready and released.decision.advanced
    assert released.contacts == [] and released.blocked is None           # nothing is withheld, nothing invented


def test_a_tier_a_company_releases_its_stored_contacts_despite_weak_evidence():
    released = handoff.release(None, run_id="run-78", company=_weak_company(), score_row=_score("A"),
                               qualification=None, contacts=CONTACTS, selected=True)
    assert released.decision.ready and released.contacts == CONTACTS and released.blocked is None
    beyond = handoff.release(None, run_id="run-78", company=_weak_company(), score_row=_score("A"),
                             qualification=None, contacts=CONTACTS, selected=False)
    assert beyond.contacts == [] and beyond.blocked["contacts_withheld"] == 1


def test_a_tier_c_company_still_withholds_its_contacts_when_held():
    released = handoff.release(None, run_id="run-78", company=_weak_company(), score_row=_score("C"),
                               qualification=None, contacts=CONTACTS, selected=True)
    assert not released.decision.ready and released.contacts == []
    assert released.blocked["contacts_withheld"] == 1


def test_contacts_of_a_score_without_lineage_stay_withheld():
    released = handoff.release(None, run_id="run-78", company=_weak_company(),
                               score_row=_score("A", metrics=MISSING_LINEAGE), qualification=None,
                               contacts=CONTACTS, selected=True)
    assert released.contacts == [] and released.blocked["reason"] == "score_lineage_missing"


# --- the automatic qualify + contact stage ------------------------------------------

def _rows(*specs):
    return [{"domain": d, "tier": t, "score": s, "metrics": m or {}, **({"disqualified": True} if dq else {})}
            for d, t, s, m, dq in specs]


def _run_stage(monkeypatch, rows, companies, top_n=10):
    seen = {}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        seen["qualify"] = (run_id, list(domains))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(conn, domains, *, on_progress=None, checkpoint_load=None,
                                checkpoint_save=None, ensure_owned=None):
        seen["contacts"] = list(domains)
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)
    monkeypatch.setattr(discover.db, "get_company", lambda conn, domain: companies.get(domain))
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)   # a new run: readable, none recorded
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    stats = discover.DiscoveryStats(region="US", run_id="run-78")
    asyncio.run(discover._auto_qualify_and_contact(None, "run-78", top_n, stats, None))
    return seen, stats


def test_weak_evidence_tier_ab_companies_are_qualified_and_looked_up_for_contacts(monkeypatch):
    rows = _rows(("onetrust.com", "A", 71.8, None, False), ("kaleris.com", "B", 68.6, None, False),
                 ("deposco.com", "B", 62.9, None, False))
    companies = {"onetrust.com": _weak_company(), "deposco.com": _weak_company(),
                 "kaleris.com": _strong_company()}

    seen, stats = _run_stage(monkeypatch, rows, companies)

    # the right run, the right companies, in score order
    assert seen["qualify"] == ("run-78", ["onetrust.com", "kaleris.com", "deposco.com"])
    assert seen["contacts"] == ["onetrust.com", "kaleris.com", "deposco.com"]
    assert stats.auto_qualify_top_n == 3
    assert stats.held_for_review == {}
    assert set(stats.advanced_with_notes) == {"onetrust.com", "deposco.com"}
    assert "research_evidence_weak" in _codes(stats.advanced_with_notes["onetrust.com"])
    assert "advanced_with_notes" in stats.as_dict()


def test_research_incomplete_tier_ab_is_still_qualified_and_looked_up(monkeypatch):
    rows = _rows(("inc.com", "A", 80, {"research_incomplete": True}, False))
    seen, _ = _run_stage(monkeypatch, rows, {"inc.com": _weak_company()})
    assert seen["qualify"][1] == ["inc.com"] and seen["contacts"] == ["inc.com"]


def test_lower_tiers_disqualified_and_unrecorded_scores_are_still_left_out(monkeypatch):
    rows = _rows(("c.com", "C", 40, None, False), ("d.com", "D", 10, None, False),
                 ("dq.com", "A", 95, None, True), ("nolineage.com", "A", 90, MISSING_LINEAGE, False),
                 ("ok.com", "B", 60, None, False))
    companies = {d: _weak_company() for d in ("c.com", "d.com", "dq.com", "nolineage.com", "ok.com")}

    seen, stats = _run_stage(monkeypatch, rows, companies)

    assert seen["qualify"][1] == ["ok.com"] and seen["contacts"] == ["ok.com"]


def test_the_cost_cap_still_limits_how_many_are_looked_up(monkeypatch):
    rows = _rows(*[(f"co{i}.com", "A" if i < 2 else "B", 90 - i, None, False) for i in range(5)])
    companies = {f"co{i}.com": _weak_company() for i in range(5)}
    seen, stats = _run_stage(monkeypatch, rows, companies, top_n=3)
    assert seen["qualify"][1] == ["co0.com", "co1.com", "co2.com"]
    assert stats.auto_qualify_top_n == 3


def test_a_score_with_no_stored_company_is_reported_not_silently_dropped(monkeypatch):
    rows = _rows(("gone.com", "A", 90, None, False), ("here.com", "B", 70, None, False))
    seen, stats = _run_stage(monkeypatch, rows, {"here.com": _weak_company()})
    assert seen["qualify"][1] == ["here.com"]
    assert stats.held_for_review == {"gone.com": [{"code": "company_missing",
                                                   "detail": "no stored company record"}]}


# --- advancing sends nothing --------------------------------------------------------

def test_the_hand_off_only_imports_and_prepares_a_campaign(monkeypatch):
    """Research's only calls into Outreach are import and campaign creation; the
    client has no way to send, and the run's id and tiers travel with both."""
    import csg.outreach_client as outreach_client_mod

    class Client:
        instances: list["Client"] = []

        def __init__(self, base):
            self.calls = []
            type(self).instances.append(self)

        def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
            # The campaign is created first now, so the import can card straight into it.
            self.calls.append(("campaign", research_run_id, tuple(tiers)))
            return {"campaign": {"campaign_id": campaign_id}, "item_count": 0, "excluded_no_contact": []}

        def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
            self.calls.append(("import", run_id, tuple(tiers)))
            wanted = list(domains or [])
            return {"imported": len(wanted), "domains": wanted, "excluded_no_contact": [], "fetch_failed": [],
                    "reconciliation": {"campaign_id": campaign_id, "selected": wanted, "carded": wanted,
                                       "missing": [], "fetch_failed": [], "complete": True,
                                       "awaiting_contact": ["b.com"]}}

        def close(self):
            pass

    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", Client)
    stats = discover.DiscoveryStats(region="US", run_id="run-78")
    stats.advanced_domains = ["a.com", "b.com"]

    asyncio.run(discover._handoff_to_outreach(load_config(), "run-78", stats, None))

    [client] = Client.instances
    # Campaign first, then the import cards into it -- Research still has no way to send.
    assert client.calls == [("campaign", "run-78", ("A", "B")), ("import", "run-78", ("A", "B"))]
    assert not [n for n in dir(outreach_client_mod.OutreachClient) if "send" in n.lower()]
    assert stats.outreach["awaiting_contact"] == [{"domain": "b.com"}]
    assert stats.outreach["campaign_id"] == discover._handoff_campaign_id("run-78")


# --- the Top-N cap: 10 companies, 8 Tier A/B, N = 5 --------------------------------------

def _ten():
    """Ten scored companies in the order the run ranks them (score, highest first):
    8 Tier A/B, 2 Tier C/D. The two lowest-scoring Tier A/B are Tier B."""
    return _rows(
        ("a1.com", "A", 91, None, False), ("a2.com", "A", 84, None, False),
        ("dq.com", "A", 80, None, True),                       # disqualified: never a candidate
        ("b1.com", "B", 72, None, False), ("b2.com", "B", 70, None, False),
        ("b3.com", "B", 66, None, False), ("b4.com", "B", 61, None, False),
        ("b5.com", "B", 55, None, False), ("c1.com", "C", 40, None, False),
        ("d1.com", "D", 12, None, False))


def test_select_top_n_takes_the_first_n_tier_ab_in_rank_order_and_reports_the_rest():
    selected, beyond = handoff.select_top_n(_ten(), 5)
    assert [r["domain"] for r in selected] == ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]
    assert [r["domain"] for r in beyond] == ["b4.com", "b5.com"]            # Tier A/B left out by the cap
    assert handoff.select_top_n(_ten(), 0) == ([], [r for r in _ten() if handoff.advances(r)])
    all_of_them, none_left = handoff.select_top_n(_ten(), 50)
    assert len(all_of_them) == 7 and none_left == []                         # the disqualified A and C/D never count


def test_the_cap_ignores_evidence_contacts_and_qualification_when_selecting():
    """A weak-evidence company inside the top N keeps its place; a strong one outside it does not get one."""
    rows = _ten()
    companies = {r["domain"]: _weak_company() for r in rows}
    companies["b5.com"] = _strong_company()                                   # best evidence, lowest rank
    selected, _ = handoff.select_top_n(rows, 5, usable=lambda r: r["domain"] in companies)
    assert "b5.com" not in [r["domain"] for r in selected]


class _Checkpoints:
    def __init__(self, preset=None):
        self.saved: dict = {}
        self.preset = preset or {}

    def load(self, key):
        return self.preset.get(key)

    def save(self, key, status, payload):
        self.saved[key] = {"status": status, "payload": payload}
        return True


def test_ten_companies_with_n_5_qualify_look_up_and_record_exactly_the_top_five(monkeypatch):
    cps = _Checkpoints()
    seen = {}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        seen["qualify"] = list(domains)
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(conn, domains, **kwargs):
        seen["contacts"] = list(domains)
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    rows = _ten()
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)   # a new run: none recorded
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)
    monkeypatch.setattr(discover.db, "get_company", lambda conn, d: _weak_company())
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    stats = discover.DiscoveryStats(region="US", run_id="run-78")

    asyncio.run(discover._auto_qualify_and_contact(
        None, "run-78", 5, stats, None, checkpoint_load=cps.load, checkpoint_save=cps.save))

    top5 = ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]
    assert seen["qualify"] == top5 and seen["contacts"] == top5               # same set, same order
    assert stats.advanced_domains == top5 and stats.auto_qualify_top_n == 5
    assert stats.not_advanced_beyond_cap == ["b4.com", "b5.com"]              # stays in the results, does not advance
    assert cps.saved[handoff.ADVANCEMENT_KEY]["payload"]["domains"] == top5   # the one record every stage reads
    assert cps.saved[handoff.ADVANCEMENT_KEY]["payload"]["top_n"] == 5
    assert set(stats.advanced_with_notes) == set(top5)                        # their weak evidence is a note, not a block
    assert stats.as_dict()["advanced_domains"] == top5


def test_a_resumed_run_keeps_the_selection_it_already_recorded(monkeypatch):
    monkeypatch.setattr(db, "outside_marks", lambda *args, **kwargs: {})      # nobody is outside the run here
    preset = {handoff.ADVANCEMENT_KEY: {"status": "done", "payload": {"domains": ["a1.com", "b1.com"]}}}
    cps = _Checkpoints(preset)
    seen = {}

    async def fake_qualify_run(conn, run_id, *, domains, **kwargs):
        seen["qualify"] = list(domains)
        return {"qualified": 2, "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(conn, domains, **kwargs):
        seen["contacts"] = list(domains)
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: _ten())
    monkeypatch.setattr(discover.db, "get_company", lambda conn, d: _weak_company())
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")
    stats = discover.DiscoveryStats(region="US", run_id="run-78")

    asyncio.run(discover._auto_qualify_and_contact(
        None, "run-78", 5, stats, None, checkpoint_load=cps.load, checkpoint_save=cps.save))

    assert seen["qualify"] == seen["contacts"] == ["a1.com", "b1.com"]
    assert handoff.ADVANCEMENT_KEY not in cps.saved                           # not rewritten


class _Outreach:
    instances: list = []

    def __init__(self, base):
        self.calls = []
        type(self).instances.append(self)

    def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
        self.calls.append(("campaign", research_run_id, tuple(tiers), domains))
        return {"campaign": {"campaign_id": campaign_id}, "item_count": 0, "excluded_no_contact": []}

    def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
        self.calls.append(("import", run_id, tuple(tiers), domains))
        wanted = list(domains or [])
        return {"imported": len(wanted), "excluded_no_contact": [], "fetch_failed": [],
                "reconciliation": {"campaign_id": campaign_id, "selected": wanted, "carded": wanted,
                                   "missing": [], "fetch_failed": [], "complete": True, "awaiting_contact": []}}

    def close(self):
        pass


def test_the_hand_off_carries_exactly_the_recorded_selection_to_import_and_campaign(monkeypatch):
    import csg.outreach_client as outreach_client_mod

    _Outreach.instances.clear()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", _Outreach)
    stats = discover.DiscoveryStats(region="US", run_id="run-78")
    stats.advanced_domains = ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]

    asyncio.run(discover._handoff_to_outreach(load_config(), "run-78", stats, None))

    [client] = _Outreach.instances
    # The campaign is created first, then the whole selection is imported straight into it.
    assert client.calls == [
        ("campaign", "run-78", ("A", "B"), stats.advanced_domains),
        ("import", "run-78", ("A", "B"), stats.advanced_domains),
    ]
    assert stats.outreach["imported"] == 5 and stats.outreach["item_count"] == 5
    assert stats.outreach["status"] == "complete"


def test_nothing_selected_means_nothing_is_handed_over(monkeypatch):
    import csg.outreach_client as outreach_client_mod

    _Outreach.instances.clear()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", _Outreach)
    stats = discover.DiscoveryStats(region="US", run_id="run-78")
    stats.advanced_domains = []

    asyncio.run(discover._handoff_to_outreach(load_config(), "run-78", stats, None))

    assert _Outreach.instances == [] and stats.outreach is None


def test_the_recorded_selection_is_read_back_and_an_unreadable_store_means_no_selection(monkeypatch):
    from csg import jobs

    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: {
        "status": "done", "payload": {"domains": ["a1.com", "a2.com"]}})
    assert handoff.advancement(None, "run-78") == frozenset({"a1.com", "a2.com"})
    assert handoff.advancement(None, None) is None

    def broken(*a, **k):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(jobs, "get_run_checkpoint", broken)
    assert handoff.advancement(None, "run-78") is None        # never lifts the gate by accident
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda *a: None)
    assert handoff.advancement(None, "run-78") is None


def test_get_run_checkpoint_returns_the_newest_job_checkpoint_for_the_run(monkeypatch):
    from csg import jobs

    class Conn:
        def select(self, table, **params):
            assert table == jobs.TABLE and params["run_id"] == "eq.run-78" and params["kind"] == "in.(discover,run_record)"
            return [{"job_id": "newest"}, {"job_id": "older"}]

    stored = {("older", "advancement"): {"status": "done", "payload": {"domains": ["x.com"]}}}
    monkeypatch.setattr(jobs, "get_checkpoint", lambda conn, job_id, key: stored.get((job_id, key)))
    assert jobs.get_run_checkpoint(Conn(), "run-78", "advancement")["payload"]["domains"] == ["x.com"]
    assert jobs.get_run_checkpoint(Conn(), "run-78", "other") is None


# --- every entry point records the same selection ------------------------------------------

class _Store:
    """An in-memory stand-in for the job and checkpoint tables."""

    def __init__(self):
        self.jobs: list[dict] = []
        self.checkpoints: dict = {}

    def install(self, monkeypatch):
        from csg import jobs

        store = self

        class Conn:
            def select(self, table, **params):
                if table == jobs.CHECKPOINT_TABLE:        # the refill records (jobs.list_run_checkpoints)
                    ids = set(params["job_id"][4:-1].split(","))
                    key = params["checkpoint_key"].split(".", 1)[1]
                    return [dict(c, job_id=j, checkpoint_key=k) for (j, k), c in store.checkpoints.items()
                            if j in ids and k == key]
                if table == "companies":                 # which companies the run placed outside its region: none
                    return []
                assert table == jobs.TABLE
                return [j for j in reversed(store.jobs) if j["run_id"] == params["run_id"].split(".", 1)[1]]

            def upsert(self, table, rows, on_conflict):
                for row in rows:
                    store.checkpoints[(row["job_id"], row["checkpoint_key"])] = row

        monkeypatch.setattr(jobs, "create", lambda conn, **kw: (
            store.jobs.append({"job_id": f"job-{len(store.jobs)}", **kw}) or store.jobs[-1]))
        monkeypatch.setattr(jobs, "get_checkpoint", lambda conn, job_id, key: store.checkpoints.get((job_id, key)))
        return Conn()

    def dashboard_job(self, run_id, key_prefix="job"):
        """The checkpoint functions a Dashboard/API job passes to the stage."""
        job_id = f"{key_prefix}-{len(self.jobs)}"
        self.jobs.append({"job_id": job_id, "run_id": run_id, "kind": "discover"})

        def save(key, status, payload):
            self.checkpoints[(job_id, key)] = {"status": status, "payload": payload}
            return True

        def load(key):
            return self.checkpoints.get((job_id, key))

        return load, save


def _stage(monkeypatch, conn, top_n, **hooks):
    seen = {"qualify": [], "contacts": []}

    async def qualify_run(c, run_id, *, domains, **kw):
        seen["qualify"].append(list(domains))
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def discover_run(c, domains, **kw):
        seen["contacts"].append(list(domains))
        return {"found": 0, "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.db, "get_scores", lambda c, run_id: _ten())
    monkeypatch.setattr(discover.db, "get_company", lambda c, d: _weak_company())
    monkeypatch.setattr(discover.qualify_mod, "qualify_run", qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda c, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda c, run_id, tiers=None: "x.jsonl")
    stats = discover.DiscoveryStats(region="US", run_id="run-78")
    asyncio.run(discover._auto_qualify_and_contact(conn, "run-78", top_n, stats, None, **hooks))
    return seen, stats


TOP5 = ["a1.com", "a2.com", "b1.com", "b2.com", "b3.com"]


def test_a_dashboard_job_and_a_command_line_run_record_the_identical_selection(monkeypatch):
    from csg import jobs

    dash, cli = _Store(), _Store()
    load, save = dash.dashboard_job("run-78")
    seen_dash, stats_dash = _stage(monkeypatch, dash.install(monkeypatch), 5,
                                   checkpoint_load=load, checkpoint_save=save)
    seen_cli, stats_cli = _stage(monkeypatch, cli.install(monkeypatch), 5)      # no job: the command line

    assert stats_dash.advanced_domains == stats_cli.advanced_domains == TOP5
    assert seen_dash["qualify"] == seen_cli["qualify"] == [TOP5]
    assert seen_dash["contacts"] == seen_cli["contacts"] == [TOP5]
    assert stats_dash.advancement_recorded is True and stats_cli.advancement_recorded is True
    # both are found by the same reader every later stage uses
    for store in (dash, cli):
        conn = store.install(monkeypatch)
        assert handoff.advancement(conn, "run-78") == frozenset(TOP5)
        payload = jobs.get_run_checkpoint(conn, "run-78", handoff.ADVANCEMENT_KEY)["payload"]
        assert payload["top_n"] == 5 and payload["domains"] == TOP5
        assert payload["beyond_cap"] == ["b4.com", "b5.com"]
    # the command-line record is a finished job row the worker never claims
    assert [j["status"] for j in cli.jobs] == ["done"] and cli.jobs[0]["kind"] == jobs.RECORD_KIND


def test_a_resumed_run_keeps_its_selection_even_if_n_changes_later(monkeypatch):
    for resume_with in ("dashboard", "cli"):
        store = _Store()
        if resume_with == "dashboard":
            load, save = store.dashboard_job("run-78")
            hooks = {"checkpoint_load": load, "checkpoint_save": save}
        else:
            hooks = {}
        conn = store.install(monkeypatch)
        first, _ = _stage(monkeypatch, conn, 5, **hooks)
        assert first["qualify"] == [TOP5]

        # the run is resumed (a new job, or a later command) with a different N
        hooks = {}
        if resume_with == "dashboard":
            store.jobs.append({"job_id": "resumed", "run_id": "run-78", "kind": "discover"})   # reads the original's record
            hooks = {"checkpoint_load": lambda key: store.checkpoints.get(("job-0", key)),
                     "checkpoint_save": lambda *a: (_ for _ in ()).throw(AssertionError("must not record twice"))}
        for later_n in (2, 8):
            again, stats = _stage(monkeypatch, conn, later_n, **hooks)
            assert again["qualify"] == [TOP5] and again["contacts"] == [TOP5], (resume_with, later_n)
            assert stats.advanced_domains == TOP5
        assert len(store.checkpoints) == 1                     # recorded once, never rewritten


def test_resuming_stalled_companies_never_reselects(monkeypatch):
    """resume_stalled re-enriches and rescores named companies only; it has no selection step,
    so the run's recorded selection (and what Outreach was handed) stays as it was."""
    import inspect

    source = inspect.getsource(discover.resume_stalled)
    assert "_auto_qualify_and_contact" not in source and "_handoff_to_outreach" not in source
    assert "select_run" not in source and "record_selection" not in source


def test_a_selection_that_cannot_be_recorded_is_not_handed_to_outreach(monkeypatch):
    import csg.outreach_client as outreach_client_mod

    _Outreach.instances.clear()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", _Outreach)
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)   # readable: nothing recorded
    seen, stats = _stage(monkeypatch, None, 5)             # ...but nothing to write to
    assert stats.advancement_recorded is False and stats.advancement_error
    assert stats.advanced_domains == TOP5                  # still shown, still the same ranking

    asyncio.run(discover._handoff_to_outreach(load_config(), "run-78", stats, None))
    assert _Outreach.instances == [] and stats.outreach is None


def test_a_selection_of_nobody_is_recorded_too(monkeypatch):
    store = _Store()
    seen, stats = _stage(monkeypatch, store.install(monkeypatch), 0)
    assert stats.advanced_domains == [] and stats.advancement_recorded is True
    assert handoff.advancement(store.install(monkeypatch), "run-78") == frozenset()


def test_the_api_route_reports_the_recorded_selection(monkeypatch):
    from csg import api, db as csg_db

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(csg_db, "connect", lambda *a, **k: Conn())
    monkeypatch.setattr(handoff, "refilled_domains", lambda conn, run_id, **kw: [])      # nobody was added
    monkeypatch.setattr(handoff, "tier_c_domains", lambda conn, run_id, **kw: [])        # nor any Tier C company
    monkeypatch.setattr(handoff, "recorded_checkpoint", lambda conn, run_id, **kw: (
        {"status": "done", "payload": {"top_n": 5, "domains": TOP5, "beyond_cap": ["b4.com"]}}
        if run_id == "run-78" else None))

    got = api.run_advancement("run-78")
    assert got == {"run_id": "run-78", "recorded": True, "top_n": 5, "domains": TOP5, "beyond_cap": ["b4.com"],
                   "recorded_domains": TOP5, "refilled": []}
    none = api.run_advancement("run-other")
    assert none["recorded"] is False and none["domains"] == []

    monkeypatch.setattr(csg_db, "latest_scores_per_domain", lambda conn: [
        {"domain": "a1.com", "run_id": "run-78"}, {"domain": "b4.com", "run_id": "run-78"},
        {"domain": "z.com", "run_id": "run-other"}])
    everyone = api.run_advancement("all")
    assert everyone["domains"] == ["a1.com"]               # each company counts under the run that scored it


def test_select_top_records_for_a_run_that_has_none_and_keeps_an_existing_one(monkeypatch):
    from typer.testing import CliRunner
    from csg import cli, db as csg_db

    store = _Store()
    conn = store.install(monkeypatch)
    monkeypatch.setattr(csg_db, "connect", lambda *a, **k: conn)
    conn.close = lambda: None
    monkeypatch.setattr(csg_db, "get_scores", lambda c, run_id: _ten())
    monkeypatch.setattr(csg_db, "get_company", lambda c, d: _weak_company())

    first = CliRunner().invoke(cli.app, ["select-top", "run-78", "5"])
    assert first.exit_code == 0, first.output
    assert "recorded" in first.output and "a1.com" in first.output and "b3.com" in first.output
    assert handoff.advancement(conn, "run-78") == frozenset(TOP5)

    again = CliRunner().invoke(cli.app, ["select-top", "run-78", "2"])      # a different N later
    assert again.exit_code == 0 and "already recorded" in again.output
    assert handoff.advancement(conn, "run-78") == frozenset(TOP5)           # unchanged
    assert len(store.checkpoints) == 1
