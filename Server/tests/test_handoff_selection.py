"""Outreach's own import and campaign code run against Research's answers.

A held company -- here one a run only matched, with contacts and an older
score -- must hand Outreach no email address under either value of
``require_contact_email``, and a run without a recorded Top-N selection admits
nobody. Outreach's real selection, import and campaign functions run against its
own in-memory test database, answered by Research's real routes. All data is
invented.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from csg import api, db, handoff
from csg.models import Company
from outreach import db as outreach_db
from outreach import ingest
from outreach.config import load_config
from outreach.research_client import ResearchClient

_spec = importlib.util.spec_from_file_location(
    "outreach_test_support",
    Path(__file__).resolve().parents[2] / "Outreach_Agent" / "tests" / "conftest.py")
support = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(support)

DOMAIN = "matched.example"
ADDRESS = "pat@matched.example"
COMPANY = Company(domain=DOMAIN, name="Matched")
CONTACTS = [{"email": ADDRESS, "first_name": "Pat", "last_name": "Lee", "source": "hunter",
             "position": "Head of Talent"}]
SCORE = {"domain": DOMAIN, "run_id": "own-run", "score": 82.0, "tier": "A", "metrics": {},
         "dimensions": {}, "explanation": []}


class _Conn:
    def close(self):
        pass


class _Assessment:
    """An assessment whose decision maker carries the looked-up address."""

    decision_makers = [SimpleNamespace(hunter_email=ADDRESS)]

    def model_dump(self, **_kwargs):
        return {"decision_makers": [{"name": "Pat Lee", "hunter_email": ADDRESS,
                                     "note": f"checked {ADDRESS.upper()}"}]}


def _research(monkeypatch, *, ready: bool):
    """The Research API's real routes over invented stored rows. ``own-run`` selected
    the company (Top N); ``new-run`` selected nobody (it only matched it)."""
    recorded = {"own-run": [DOMAIN], "new-run": []}
    monkeypatch.setattr(handoff, "recorded_checkpoint", lambda conn, run_id, **kw: (
        {"status": "done", "payload": {"top_n": 1, "domains": recorded[run_id]}} if run_id in recorded else None))
    monkeypatch.setattr(handoff, "refilled_domains", lambda conn, run_id, **kw: [])      # nobody was added
    monkeypatch.setattr(handoff, "tier_c_domains", lambda conn, run_id, **kw: [])        # nor any Tier C company
    monkeypatch.setattr(db, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(db, "get_company", lambda *a: COMPANY.model_copy(deep=True))
    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [dict(SCORE)] if ready else [])
    monkeypatch.setattr(db, "get_validated_postings", lambda *a, **k: [])
    monkeypatch.setattr(db, "get_qualification",
                        lambda *a: {"pain_summary": "p", "recommended_angle": "a"} if ready else None)
    monkeypatch.setattr(db, "get_qualification_attempt", lambda *a: None)
    monkeypatch.setattr(db, "get_contacts", lambda *a: [dict(c) for c in CONTACTS])
    monkeypatch.setattr(db, "latest_score_for_domain", lambda *a: dict(SCORE))
    monkeypatch.setattr(db, "latest_research_assessment", lambda *a: _Assessment())
    if ready:
        monkeypatch.setattr(handoff, "hold_reasons", lambda *a, **k: [])


class _Client(ResearchClient):
    """Outreach's client, answered by the Research functions instead of HTTP."""

    def __init__(self, cfg=None):
        pass

    def close(self):
        pass

    def companies(self, run_id, **kwargs):
        return [{"domain": DOMAIN, "tier": "A", "score": 82.0, "existing_match": True}]

    def advancement(self, run_id):
        answer = api.run_advancement(run_id)
        return answer if answer["recorded"] else None

    def company_detail(self, run_id, domain):
        return json.loads(json.dumps(api.company_detail(run_id, domain), default=str))


def _outreach(monkeypatch, require_contact_email: bool):
    monkeypatch.setattr(ingest, "ResearchClient", _Client)
    monkeypatch.setattr(ingest, "draft_message", lambda *a, **k: SimpleNamespace(
        subject="s", body="b", personalized_from="qualification"))
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}),
                            "require_contact_email": require_contact_email, "min_score": None}
    return cfg, support.FakeConn()


@pytest.mark.parametrize("require_contact_email", [True, False])
def test_a_held_company_hands_outreach_no_address(monkeypatch, require_contact_email):
    _research(monkeypatch, ready=False)
    cfg, conn = _outreach(monkeypatch, require_contact_email)

    detail = _Client().company_detail("new-run", DOMAIN)
    assert detail["contacts"] == [] and detail["outreach_ready"] is False
    assert detail["handoff_blocked"]["contacts_withheld"] == 1
    assert "not_scored_in_run" in detail["handoff_blocked"]["reasons"]
    assert ADDRESS not in json.dumps(detail).lower()

    # The run selected nobody, so the company is blocked by the cap before its
    # readiness is even asked -- under either value of the setting.
    imported, excluded, blocked, _ = ingest.import_prospects_detailed(conn, cfg, "new-run", tiers=["A", "B"])
    assert imported == [] and excluded == []
    assert [b["domain"] for b in blocked] == [DOMAIN]
    assert ADDRESS not in json.dumps(conn.tables, default=str).lower()

    with pytest.raises(ValueError, match="no eligible cached prospects"):
        ingest.create_campaign_from_prospects(conn, cfg, research_run_id="new-run", tiers=["A", "B"])
    assert not conn.tables.get("outreach_items")


@pytest.mark.parametrize("require_contact_email", [True, False])
def test_a_ready_company_is_handed_over_as_before(monkeypatch, require_contact_email):
    _research(monkeypatch, ready=True)
    cfg, conn = _outreach(monkeypatch, require_contact_email)

    imported, excluded = ingest.import_prospects(conn, cfg, "own-run", tiers=["A", "B"])
    assert excluded == [] and imported[0].contact_email == ADDRESS and imported[0].advanced
    campaign, _ = ingest.create_campaign_from_prospects(
        conn, cfg, research_run_id="own-run", tiers=["A", "B"])
    assert [i["to_email"] for i in conn.tables["outreach_items"]] == [ADDRESS]


def test_review_shows_held_contacts_without_making_them_eligible(monkeypatch):
    _research(monkeypatch, ready=False)
    review = api.company_review_contacts("new-run", DOMAIN)
    assert review["review_only"] is True and review["outreach_eligible"] is False
    assert [c["email"] for c in review["review_contacts"]] == [ADDRESS]
    assert "contacts" not in review  # nothing Outreach's mapping would read


@pytest.mark.parametrize("require_contact_email", [True, False])
def test_an_earlier_cached_prospect_is_left_alone_by_a_run_without_a_selection(monkeypatch, require_contact_email):
    """A later run that never recorded a selection is refused outright, so what Outreach already
    cached stays exactly as it was -- whatever the address setting."""
    _research(monkeypatch, ready=True)
    cfg, conn = _outreach(monkeypatch, require_contact_email)
    ingest.import_prospects(conn, cfg, "own-run", tiers=["A", "B"])
    before = json.dumps(conn.tables["prospects"], default=str, sort_keys=True)
    assert outreach_db.get_prospect(conn, DOMAIN).contact_email == ADDRESS

    monkeypatch.setattr(db, "get_scores", lambda conn, run_id: [])
    monkeypatch.setattr(db, "get_qualification", lambda *a: None)
    monkeypatch.setattr(handoff, "hold_reasons", lambda *a, **k: [{"code": "x", "detail": "y"}])
    with pytest.raises(Exception, match="no recorded Top-N selection"):
        ingest.import_prospects(conn, cfg, "later-run", tiers=["A", "B"])
    assert json.dumps(conn.tables["prospects"], default=str, sort_keys=True) == before


# --- what the Research Agent's service token may call ------------------------------------------------

@pytest.mark.parametrize("method,path,allowed", [
    ("POST", "/outreach/import", True),
    ("GET", "/outreach/jobs/j1", True),
    ("POST", "/outreach/campaigns", True),
    ("GET", "/outreach/runs/disc-1/campaign", True),
    ("POST", "/outreach/campaigns/c1/prospects", True),
    ("DELETE", "/outreach/research/runs/disc-1", True),
    ("GET", "/outreach/campaigns", False),
    ("GET", "/outreach/runs/disc-1/x/campaign", False),
    ("POST", "/outreach/campaigns/c1/send", False),
    ("POST", "/outreach/items/i1/approve", False),
    ("POST", "/outreach/prospects/a.com/contacts", False),
    ("DELETE", "/outreach/prospects/a.com", False),
])
def test_the_service_token_reaches_only_the_handoff_routes(method, path, allowed):
    import app
    assert app._is_research_service_request(method, path) is allowed
