"""Selection logic: create_campaign_from_prospects must pick the configured
top-N *contactable* cached prospects, restricted to qualified tiers, ranked
by score -- never padding a send slot with a prospect that has no contact
email (a Tier A/B one is prepared in needs_review instead, any other tier is
excluded) -- and must never call the Research API (it only reads what's
already cached)."""

from __future__ import annotations

import pytest

from outreach import db, ingest
from outreach.config import load_config
from outreach.models import ImportedProspect
from outreach.personalize import DraftedMessage


def _seed(conn, domain: str, tier: str, score: float, has_contact: bool = True, qualified: bool = False,
          advanced: bool = True) -> None:
    """`advanced`: Research selected this company (Top N) and said so in its hand-off decision.
    True is the normal case; a test about a prospect cached WITHOUT that stamp says advanced=False."""
    db.upsert_prospect(conn, ImportedProspect(
        research_domain=domain, research_run_id="run1", tier=tier, score=score,
        contact_email=f"contact@{domain}" if has_contact else None,
        pain_summary="hiring urgently for ML roles" if qualified else None,
        raw_prospect={"handoff": {"ready": True, "advanced": True}} if advanced else {},
    ))


def test_top_n_selected_by_score_descending(conn):
    cfg = load_config()
    _seed(conn, "low.com", "A", 60)
    _seed(conn, "high.com", "A", 95)
    _seed(conn, "mid.com", "B", 75)

    campaign, excluded = ingest.create_campaign_from_prospects(conn, cfg, limit=2, tiers=["A", "B"])
    items = db.list_items(conn, campaign_id=campaign.campaign_id)

    assert len(items) == 2
    domains = {i.research_domain for i in items}
    assert domains == {"high.com", "mid.com"}  # low.com (60) excluded, only top 2 by score
    assert excluded == []


def test_assessment_data_does_not_change_campaign_selection(conn):
    cfg = load_config()
    assessment = {
        "readiness_status": "unverified_pipeline",
        "category_assessments": [{"category": "startup", "membership": "unknown"}],
        "hiring_model_assessments": [{
            "model": "offshore", "openness": "unknown", "evidence_status": "unavailable",
        }],
    }
    for domain, score in [("high.com", 95), ("mid.com", 75), ("low.com", 60)]:
        db.upsert_prospect(conn, ImportedProspect(
            research_domain=domain, research_run_id="run1", tier="A", score=score,
            contact_email=f"contact@{domain}", raw_prospect={"research_assessment": assessment, "handoff": {"ready": True, "advanced": True}},
        ))

    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=2, tiers=["A"])

    assert {item.research_domain for item in db.list_items(conn, campaign_id=campaign.campaign_id)} == {
        "high.com", "mid.com",
    }


def test_limit_never_padded_with_contact_less_prospects(conn):
    """With N=3 and 5 qualified A/B companies where only 2 have a contact,
    the campaign sends-selects exactly those 2 contactable ones -- never pads
    the remaining slot with a contact-less prospect just because `limit`
    allows more. `limit` is a ceiling on the contactable pool, not a target
    to fill regardless of contactability. The 3 contact-less selected
    prospects are still prepared, as needs_review items with no address."""
    cfg = load_config()
    _seed(conn, "top-no-contact.com", "A", 99, has_contact=False, advanced=True)
    _seed(conn, "second-no-contact.com", "A", 90, has_contact=False, advanced=True)
    _seed(conn, "third-has-contact.com", "B", 70, has_contact=True)
    _seed(conn, "fourth-has-contact.com", "A", 60, has_contact=True)
    _seed(conn, "fifth-no-contact.com", "B", 50, has_contact=False, advanced=True)

    campaign, excluded = ingest.create_campaign_from_prospects(conn, cfg, limit=3, tiers=["A", "B"])
    items = {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}

    assert set(items) == {
        "third-has-contact.com", "fourth-has-contact.com",
        "top-no-contact.com", "second-no-contact.com", "fifth-no-contact.com",
    }
    for domain in ("top-no-contact.com", "second-no-contact.com", "fifth-no-contact.com"):
        assert items[domain].stage == "needs_review" and items[domain].to_email is None
    assert all(items[d].to_email for d in ("third-has-contact.com", "fourth-has-contact.com"))
    assert excluded == []  # nothing selected is left out for lacking a contact


def test_limit_fills_all_slots_from_contactable_when_enough_exist(conn):
    """When there are already >= N contactable prospects, a contact-less
    prospect never takes one of the N send slots, even if it outscores them --
    it is prepared alongside, held in needs_review with no address."""
    cfg = load_config()
    _seed(conn, "no-contact-highest.com", "A", 99, has_contact=False, advanced=True)
    _seed(conn, "contact-a.com", "A", 80, has_contact=True)
    _seed(conn, "contact-b.com", "A", 70, has_contact=True)
    _seed(conn, "contact-c.com", "B", 60, has_contact=True)
    _seed(conn, "contact-d.com", "B", 50, has_contact=True)  # past limit=3

    campaign, excluded = ingest.create_campaign_from_prospects(conn, cfg, limit=3, tiers=["A", "B"])
    items = {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}

    assert set(items) == {"contact-a.com", "contact-b.com", "contact-c.com", "no-contact-highest.com"}
    assert "contact-d.com" not in items
    assert items["no-contact-highest.com"].stage == "needs_review"
    assert items["no-contact-highest.com"].to_email is None
    assert excluded == []


def test_no_cached_prospects_for_run_raises_instead_of_creating_empty_campaign(conn):
    """A research run with nothing imported yet (still discovering, or the
    import step just hasn't run) must never silently produce a zero-item
    campaign -- the caller (API route / Dashboard) needs a clear error to
    surface instead."""
    cfg = load_config()
    _seed(conn, "other-run.com", "A", 80)  # cached, but for a different run_id

    with pytest.raises(ValueError, match="no contactable cached prospects"):
        ingest.create_campaign_from_prospects(conn, cfg, research_run_id="run-with-nothing", tiers=["A", "B"])


def test_no_contactable_prospects_raises_for_tiers_that_need_a_contact(conn):
    """Tier C/D companies that all lack a contact must not produce an
    empty-but-technically-created campaign -- same error path as having
    nothing cached at all, since there is nothing sendable either way."""
    cfg = load_config()
    _seed(conn, "nocontact-c.com", "C", 60, has_contact=False, advanced=False)   # Tier C/D are never advanced
    _seed(conn, "nocontact-d.com", "D", 40, has_contact=False, advanced=False)

    with pytest.raises(ValueError, match="no contactable cached prospects"):
        ingest.create_campaign_from_prospects(conn, cfg, tiers=["C", "D"])


def test_tier_filter_excludes_unwanted_tiers(conn):
    cfg = load_config()
    _seed(conn, "a-tier.com", "A", 80)
    _seed(conn, "c-tier.com", "C", 90)  # higher score, but wrong tier

    campaign, excluded = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A", "B"])
    items = db.list_items(conn, campaign_id=campaign.campaign_id)

    assert [i.research_domain for i in items] == ["a-tier.com"]
    assert excluded == []


def test_an_advanced_prospect_without_a_contact_email_is_prepared_not_excluded(conn):
    """A prospect Research selected (Top N) with no contact email still enters the
    campaign: an item in needs_review, no address, so it can be sent only once a
    contact exists. Being selected, not its tier, decides that it advances."""
    cfg = load_config()
    _seed(conn, "nocontact.com", "A", 99, has_contact=False, advanced=True)
    _seed(conn, "hascontact.com", "A", 50, has_contact=True, advanced=True)

    campaign, excluded = ingest.create_campaign_from_prospects(
        conn, cfg, limit=10, tiers=["A"], research_run_id="run1")
    items = {i.research_domain: i for i in db.list_items(conn, campaign_id=campaign.campaign_id)}

    assert set(items) == {"nocontact.com", "hascontact.com"}
    assert items["nocontact.com"].stage == "needs_review"
    assert items["nocontact.com"].to_email is None
    assert campaign.research_run_id == "run1"
    assert excluded == []


def test_a_tier_ab_prospect_without_a_contact_that_was_not_selected_is_excluded(conn):
    """Tier alone advances nothing: a Tier A prospect Research did not select and
    that has no contact keeps the old rule."""
    cfg = load_config()
    _seed(conn, "beyond-cap.com", "A", 99, has_contact=False, advanced=False)
    _seed(conn, "hascontact.com", "A", 50, has_contact=True)

    campaign, excluded = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A"])
    items = {i.research_domain for i in db.list_items(conn, campaign_id=campaign.campaign_id)}

    assert items == {"hascontact.com"}
    assert {e["domain"] for e in excluded} == {"beyond-cap.com"}


def test_domains_restrict_the_campaign_to_the_selection_and_the_default_limit_does_not_cut_it(conn, monkeypatch):
    """Research passes its Top-N selection; Outreach prepares exactly those, however
    many, and nobody else cached for the run."""
    monkeypatch.setattr(
        ingest, "draft_message",
        lambda cfg, p, **kwargs: DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary"),
    )
    cfg = load_config()
    cfg.raw["selection"] = {**cfg.raw.get("selection", {}), "limit": 2}   # a default smaller than the selection
    for i in range(5):
        _seed(conn, f"sel{i}.com", "A", 90 - i, advanced=True)
    _seed(conn, "other.com", "A", 99)           # cached for the run, not selected

    campaign, _ = ingest.create_campaign_from_prospects(
        conn, cfg, research_run_id="run1", tiers=["A", "B"], domains=[f"sel{i}.com" for i in range(5)])
    items = {i.research_domain for i in db.list_items(conn, campaign_id=campaign.campaign_id)}

    assert items == {f"sel{i}.com" for i in range(5)}


def test_lower_tiers_never_enter_a_campaign_with_or_without_a_contact(conn):
    """Research advances only Tier A/B from a recorded selection, so a Tier C
    prospect is never stamped and never prepared -- a contact email no longer
    admits it."""
    cfg = load_config()
    _seed(conn, "nocontact-c.com", "C", 70, has_contact=False, advanced=False)
    _seed(conn, "hascontact-c.com", "C", 60, has_contact=True, advanced=False)

    with pytest.raises(ValueError, match="no contactable cached prospects"):
        ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["C"])
    assert db.list_items(conn) == []


def test_preparing_a_campaign_sends_nothing_and_a_contactless_item_cannot_be_sent(conn, monkeypatch):
    """Advancing is drafting only: no email goes out when the campaign is
    prepared, and the contact-less item is never selected for sending."""
    from outreach import pipeline

    sent = []
    monkeypatch.setattr(pipeline, "send_via_channel", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(
        ingest, "draft_message",
        lambda cfg, p, **kwargs: DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary"),
    )
    cfg = load_config()
    _seed(conn, "nocontact.com", "A", 99, has_contact=False, qualified=True, advanced=True)

    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A"])
    [item] = db.list_items(conn, campaign_id=campaign.campaign_id)
    assert sent == []
    # Even a personalized draft waits: there is no address to send it to.
    assert item.stage == "needs_review" and item.personalized_from == "pain_summary"

    stats = pipeline.send_campaign(conn, cfg, campaign.campaign_id)
    assert sent == [] and stats.total == 0
    assert db.get_item(conn, item.item_id).stage == "needs_review"


def test_prospect_with_contact_but_no_qualification_needs_review(conn):
    """Having a contact email is not enough on its own -- a prospect that
    was never LLM-qualified still can't be trusted with a real personalized
    draft, so it needs review too (the two gates are independent)."""
    cfg = load_config()
    _seed(conn, "unqualified.com", "A", 80, has_contact=True, qualified=False)

    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A"])
    item = db.list_items(conn, campaign_id=campaign.campaign_id)[0]

    assert item.stage == "needs_review"
    assert item.to_email == "contact@unqualified.com"  # contact IS present -- only the qualification gate held it back


def test_created_items_with_research_data_start_pending(conn, monkeypatch):
    """A prospect that drafts as genuinely personalized (LLM available and
    used pain_summary/recommended_angle) goes straight to pending --
    send-ready. Stubs draft_message so this test doesn't depend on a real
    LLM call, only on ingest.py's stage-gating logic."""
    monkeypatch.setattr(
        ingest, "draft_message",
        lambda cfg, p, **kwargs: DraftedMessage(subject="Hi", body="body", personalized_from="pain_summary"),
    )
    cfg = load_config()
    _seed(conn, "acme.com", "A", 80, qualified=True)

    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A"])
    item = db.list_items(conn, campaign_id=campaign.campaign_id)[0]

    assert item.stage == "pending"
    assert item.to_email == "contact@acme.com"


def test_created_items_without_research_data_need_review(conn, monkeypatch):
    """A prospect with no pain_summary/recommended_angle can only get a
    generic template draft -- it must NOT enter pending on its own, it waits
    in needs_review for a person (or a future re-draft once qualified)."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY_2", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    cfg = load_config()
    _seed(conn, "nodata.com", "A", 80, qualified=False)

    campaign, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=10, tiers=["A"])
    item = db.list_items(conn, campaign_id=campaign.campaign_id)[0]

    assert item.stage == "needs_review"
    assert item.personalized_from == "template_only"


def test_best_contact_prefers_verified_over_higher_raw_confidence():
    contacts = [
        {"email": "unverified@acme.com", "seniority": "senior", "confidence": 99, "verification": None},
        {"email": "verified@acme.com", "seniority": "senior", "confidence": 60, "verification": "valid"},
    ]
    assert ingest._best_contact(contacts)["email"] == "verified@acme.com"


def test_best_contact_prefers_executive_over_senior_at_equal_verification():
    contacts = [
        {"email": "senior@acme.com", "seniority": "senior", "confidence": 95, "verification": "valid"},
        {"email": "exec@acme.com", "seniority": "executive", "confidence": 70, "verification": "valid"},
    ]
    assert ingest._best_contact(contacts)["email"] == "exec@acme.com"


def test_best_contact_falls_back_to_confidence_when_tied():
    contacts = [
        {"email": "low@acme.com", "seniority": "executive", "confidence": 40, "verification": "valid"},
        {"email": "high@acme.com", "seniority": "executive", "confidence": 90, "verification": "valid"},
    ]
    assert ingest._best_contact(contacts)["email"] == "high@acme.com"


def test_best_contact_empty_list_returns_empty_dict():
    assert ingest._best_contact([]) == {}


def test_to_imported_prospect_uses_best_contact_not_first():
    detail = {
        "company": {"domain": "acme.com", "name": "Acme"},
        "score": {"tier": "A", "score": 80},
        "qualification": {},
        "postings": [],
        "contacts": [
            {"email": "first@acme.com", "first_name": "First", "last_name": "Person",
             "seniority": "senior", "confidence": 99, "verification": None},
            {"email": "exec@acme.com", "first_name": "Exec", "last_name": "Person",
             "seniority": "executive", "confidence": 80, "verification": "valid"},
        ],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.contact_email == "exec@acme.com"
    assert prospect.contact_name == "Exec Person"


def test_to_imported_prospect_preserves_research_assessment_verbatim():
    assessment = {
        "assessment_id": "assessment-7",
        "assessment_version": 7,
        "schema_version": 1,
        "assessed_at": "2026-11-05T12:00:00Z",
        "readiness_status": "contact_enrichment_pending",
        "category_assessments": [
            {"category": "startup", "membership": "match", "evidence_status": "inferred",
             "evidence_ids": ["stage-source", "size-source"]},
            {"category": "smb", "membership": "conflicted", "evidence_status": "verified",
             "evidence_ids": ["size-source-a", "size-source-b"]},
            {"category": "system_integrator", "membership": "unknown",
             "evidence_status": "unavailable", "evidence_ids": []},
        ],
        "hiring_model_assessments": [
            {"model": "onshore", "openness": "open", "evidence_status": "verified",
             "confidence": "high", "evidence_ids": ["us-role"]},
            {"model": "nearshore", "openness": "unknown", "evidence_status": "unavailable",
             "confidence": None, "evidence_ids": []},
            {"model": "offshore", "openness": "open", "evidence_status": "inferred",
             "confidence": "medium", "evidence_ids": ["india-role"]},
        ],
        "evidence": [
            {"evidence_id": "india-role", "criterion": "role_link", "claim": {"country": "India"},
             "evidence_status": "verified", "confidence": "high",
             "source_url": "https://example.com/careers/india"},
        ],
    }
    detail = {
        "company": {"domain": "acme.com", "name": "Acme", "hiring_signal": "confirmed"},
        "score": {"tier": "A", "score": 82.5},
        "postings": [{"delivery_fit": "LATAM", "title": "Software Engineer"}],
        "research_assessment": assessment,
        "contacts": [{"email": "jane@acme.com"}],
    }

    prospect = ingest._to_imported_prospect(detail, "run1")

    assert prospect.raw_prospect["research_assessment"] == assessment
    assert prospect.raw_prospect["score"] == detail["score"]
    assert prospect.raw_prospect["postings"][0]["delivery_fit"] == "LATAM"
    assert prospect.raw_prospect["research_assessment"]["hiring_model_assessments"][2]["evidence_status"] == "inferred"


def test_to_imported_prospect_accepts_legacy_detail_without_assessment():
    detail = {
        "company": {"domain": "legacy.com", "name": "Legacy Co"},
        "score": {"tier": "B", "score": 64},
        "postings": [], "contacts": [{"email": "contact@legacy.com"}],
    }

    prospect = ingest._to_imported_prospect(detail, "run1")

    assert prospect.research_domain == "legacy.com"
    assert "research_assessment" not in prospect.raw_prospect


def test_import_prospects_caches_research_assessment_detail_verbatim(conn, monkeypatch):
    assessment = {
        "assessment_id": "assessment-e2e",
        "assessment_version": 4,
        "readiness_status": "contact_enrichment_pending",
        "category_assessments": [
            {"category": "startup", "membership": "match", "evidence_status": "verified",
             "evidence_ids": ["size", "stage"]},
            {"category": "smb", "membership": "match", "evidence_status": "verified",
             "evidence_ids": ["size"]},
        ],
        "hiring_model_assessments": [{
            "model": "offshore", "openness": "open", "evidence_status": "inferred",
            "confidence": "low", "evidence_ids": ["india-role"],
        }],
        "evidence": [{
            "evidence_id": "india-role", "criterion": "role_link", "claim": {"country": "India"},
            "evidence_status": "verified", "confidence": "high",
            "source_url": "https://example.com/jobs/in",
        }],
    }
    detail = {
        "company": {"domain": "e2e.example", "name": "E2E Example", "hiring_signal": "confirmed"},
        "score": {"tier": "A", "score": 81},
        "qualification": {"pain_summary": "Research summary"},
        "postings": [{"title": "Engineer", "delivery_fit": "US"}],
        "research_assessment": assessment,
        "contacts": [{"email": "leader@e2e.example"}],
        "outreach_ready": True,
    }

    class FakeResearchClient:
        def __init__(self, _cfg):
            pass

        def qualified_prospects(self, *_args, **_kwargs):
            return [detail], []

        def close(self):
            pass

    monkeypatch.setattr(ingest, "ResearchClient", FakeResearchClient)

    imported, excluded = ingest.import_prospects(conn, load_config(), "run-e2e")

    cached = db.get_prospect(conn, "e2e.example")
    assert excluded == []
    assert len(imported) == 1
    assert cached.raw_prospect["research_assessment"] == assessment
    assert cached.raw_prospect["postings"][0]["delivery_fit"] == "US"
    assert cached.raw_prospect["research_assessment"]["hiring_model_assessments"][0]["evidence_status"] == "inferred"


def test_to_imported_prospect_carries_hiring_signal():
    """Regression: hiring_signal must survive the Research -> Outreach
    handoff so an empty open_reqs list is never silently read here as
    'confirmed no openings' -- see Research_Agent's models.HiringSignal and
    personalize.py's _render_open_reqs."""
    detail = {
        "company": {"domain": "acme.com", "name": "Acme", "hiring_signal": "unknown"},
        "score": {"tier": "B", "score": 40},
        "qualification": {},
        "postings": [],
        "contacts": [{"email": "jane@acme.com"}],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.hiring_signal == "unknown"


def test_to_imported_prospect_confirmed_hiring_signal():
    detail = {
        "company": {"domain": "acme.com", "name": "Acme", "hiring_signal": "confirmed"},
        "score": {"tier": "B", "score": 40},
        "qualification": {},
        "postings": [],
        "contacts": [{"email": "jane@acme.com"}],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.hiring_signal == "confirmed"


def test_to_imported_prospect_flags_qualification_failed():
    """Regression: a company whose Research Agent qualification attempt
    failed (and never succeeded) must be surfaced as qualification_failed on
    the Outreach snapshot -- previously the only signal was pain_summary
    being None, which is identical to 'never attempted' and let a real
    failure render the same as an untried company on the Prospects page."""
    detail = {
        "company": {"domain": "acme.com", "name": "Acme"},
        "score": {"tier": "A", "score": 80},
        "qualification": None,
        "qualification_attempt": {
            "status": "failed", "error_reason": "rate_limited",
            "error_detail": "429", "attempt_count": 4,
        },
        "postings": [],
        "contacts": [{"email": "jane@acme.com"}],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.qualification_failed is True
    assert prospect.pain_summary is None


def test_to_imported_prospect_success_wins_over_a_stale_failed_attempt():
    """A domain that failed once and then succeeded on retry must NOT be
    flagged as failed -- the qualification dict (a real success) always
    takes precedence over an older failed attempt record."""
    detail = {
        "company": {"domain": "acme.com", "name": "Acme"},
        "score": {"tier": "A", "score": 80},
        "qualification": {"pain_summary": "recovered", "recommended_angle": "angle"},
        "qualification_attempt": {
            "status": "succeeded", "error_reason": None,
            "error_detail": None, "attempt_count": 2,
        },
        "postings": [],
        "contacts": [{"email": "jane@acme.com"}],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.qualification_failed is False
    assert prospect.pain_summary == "recovered"


def test_to_imported_prospect_never_attempted_is_not_flagged_as_failed():
    detail = {
        "company": {"domain": "acme.com", "name": "Acme"},
        "score": {"tier": "A", "score": 80},
        "qualification": None,
        "qualification_attempt": None,
        "postings": [],
        "contacts": [{"email": "jane@acme.com"}],
    }
    prospect = ingest._to_imported_prospect(detail, "run1")
    assert prospect.qualification_failed is False


def test_prospect_already_in_an_active_campaign_is_not_queued_again(conn):
    cfg = load_config()
    _seed(conn, "once.com", "A", 90)
    _seed(conn, "fresh.com", "A", 80)
    first, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=1, tiers=["A"])
    assert [i.research_domain for i in db.list_items(conn, campaign_id=first.campaign_id)] == ["once.com"]

    second, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=5, tiers=["A"])
    assert [i.research_domain for i in db.list_items(conn, campaign_id=second.campaign_id)] == ["fresh.com"]


def test_failed_item_does_not_block_a_new_campaign_item(conn):
    cfg = load_config()
    _seed(conn, "retry.com", "A", 90)
    first, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=5, tiers=["A"])
    (item,) = db.list_items(conn, campaign_id=first.campaign_id)
    db.update_item_fields(conn, item.item_id, stage="failed")

    second, _ = ingest.create_campaign_from_prospects(conn, cfg, limit=5, tiers=["A"])
    assert [i.research_domain for i in db.list_items(conn, campaign_id=second.campaign_id)] == ["retry.com"]


def test_every_prospect_already_queued_raises_instead_of_empty_campaign(conn):
    cfg = load_config()
    _seed(conn, "only.com", "A", 90)
    ingest.create_campaign_from_prospects(conn, cfg, limit=5, tiers=["A"])
    with pytest.raises(ValueError):
        ingest.create_campaign_from_prospects(conn, cfg, limit=5, tiers=["A"])
