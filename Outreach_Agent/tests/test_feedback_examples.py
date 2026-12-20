"""Human-written examples: which emails qualify, which few are chosen, how they are shown, and that nothing from
another company reaches a new email."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from test_drafting_v2 import MIDDLE, Model, answer, prospect as northwind

from outreach import db, drafting, personalize
from outreach.config import load_config
from outreach.learning import examples, snapshots, usage
from outreach.learning.context import ContextBuilder, learning_context_for, render_insight_line
from outreach.learning.models import LearningInsight
from outreach.models import Campaign, ImportedProspect, OutreachItem

SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
RISK_BODY = ("Hi Priya,\n\nRiskonnect has 12 open roles across risk and compliance engineering, and the Senior Backend "
             "Engineer post has been listed since September. Hiring for that kind of role usually takes longer than a team "
             "expects. Are you the right person to talk to about it, or is someone else closer? Reach me at "
             "affan@careersourcegroup.com or visit https://riskonnect.com/careers.\n\nBest,\n" + SIG)
AI_BODY = "Hi Priya,\n\nA generic AI draft that says nothing specific at all.\n\nBest,\n" + SIG


def _now():
    return db.utcnow()


def add_example(conn, item_id, company="Riskonnect", domain="riskonnect.com", contact="Priya Shah", *, stage="pending",
                sent_days_ago=None, positive=False, declined=False, tier="B", industry="Risk software",
                position="Head of Talent", body=RISK_BODY, subject="Backend hiring at Riskonnect", typed=True,
                backfilled=False, then_ai=False, campaign="c1"):
    db.upsert_prospect(conn, ImportedProspect(research_domain=domain, name=company, tier=tier, industry=industry,
                                              contact_name=contact, contact_position=position, contact_email=f"p@{domain}"))
    if not any(c["campaign_id"] == campaign for c in conn.tables.get("campaigns", [])):
        db.create_campaign(conn, Campaign(campaign_id=campaign, name=campaign, research_run_id="r"))
    db.create_item(conn, OutreachItem(
        item_id=item_id, campaign_id=campaign, research_domain=domain, stage="not_interested" if declined else stage,
        subject=subject, body=body, personalized_from="manual_edit", to_email=f"p@{domain}",
        sent_at=(_now() - timedelta(days=sent_days_ago)).isoformat() if sent_days_ago is not None else None))
    common = dict(item_id=item_id, campaign_id=campaign, research_domain=domain, contact_name=contact, source="t")
    snapshots.record_snapshot(conn, kind=snapshots.AI_DRAFT, subject="ai", body=AI_BODY, original_ai_available=True, **common)
    if typed:
        snapshots.record_snapshot(conn, kind=snapshots.HUMAN_EDIT, subject=subject, body=body, backfilled=backfilled,
                                  original_ai_available=False if backfilled else None, actor="user", **common)
    if then_ai:
        snapshots.record_snapshot(conn, kind=snapshots.AI_DRAFT, subject="again", body=AI_BODY + " x", **common)
    if positive:
        conn.tables.setdefault("conversation_messages", []).append({
            "message_id": f"m-{item_id}", "item_id": item_id, "direction": "inbound", "intent": "interested",
            "created_at": _now().isoformat()})


# --- who qualifies -----------------------------------------------------------------------------------------

def test_only_emails_a_person_typed_qualify(conn):
    add_example(conn, "typed")
    add_example(conn, "ai_only", domain="a.com", company="A", typed=False)
    snapshots.record_snapshot(conn, item_id="ai_only", campaign_id="c1", research_domain="a.com", kind=snapshots.REVISION,
                              source="t", subject="s", body=RISK_BODY)             # a directed rewrite is the MODEL's text

    eligible, excluded = examples.collect(conn)

    assert [e.item_id for e in eligible] == ["typed"]
    assert excluded == []                      # the others were never candidates (no typed edit), so not "excluded"


def test_declined_failed_replaced_and_too_short_emails_are_excluded_with_the_reason(conn):
    add_example(conn, "declined", domain="d.com", company="D", sent_days_ago=10, declined=True)
    add_example(conn, "failed", domain="f.com", company="F", stage="failed")
    add_example(conn, "replaced", domain="r.com", company="R", then_ai=True)
    add_example(conn, "short", domain="s.com", company="S", body="Hi Priya,\n\nToo short.\n\nBest,\n" + SIG)
    add_example(conn, "placeholder", domain="p.com", company="P", body=RISK_BODY.replace("Riskonnect has", "{{company}} has"))
    add_example(conn, "fixture", domain="test-pending.csg-internal.invalid", company="T")
    add_example(conn, "ok", domain="ok.com", company="Ok")

    eligible, excluded = examples.collect(conn)

    assert [e.item_id for e in eligible] == ["ok"]
    why = {e["item_id"]: e["reason"] for e in excluded}
    assert "declined" in why["declined"] and "send failed" in why["failed"] and "replaced by a model" in why["replaced"]
    assert "too short" in why["short"] and "placeholder" in why["placeholder"] and "fixture" in why["fixture"]


def test_pending_and_merely_sent_emails_are_style_examples_never_proven_successes(conn):
    add_example(conn, "pending", domain="a.com", company="A", stage="pending")
    add_example(conn, "young", domain="b.com", company="B", stage="sent", sent_days_ago=2)
    add_example(conn, "quiet", domain="c.com", company="C", stage="sent", sent_days_ago=30)
    add_example(conn, "won", domain="d.com", company="D", stage="replied", sent_days_ago=30, positive=True)

    outcome = {e.item_id: e.outcome for e in examples.collect(conn)[0]}

    assert outcome == {"pending": examples.APPROVED_UNSENT, "young": examples.WAITING, "quiet": examples.NEUTRAL_SENT,
                       "won": examples.POSITIVE}
    assert {k for k, v in outcome.items() if v == examples.POSITIVE} == {"won"}        # sent is never "success"
    assert "not sent yet (style only)" in examples.OUTCOME_LABEL[examples.APPROVED_UNSENT]


def test_backfilled_existing_emails_are_usable_and_say_so(conn):
    add_example(conn, "legacy", backfilled=True)
    [ex] = examples.collect(conn)[0]
    assert ex.backfilled is True and ex.outcome == examples.APPROVED_UNSENT


# --- choosing a few -----------------------------------------------------------------------------------------

def test_a_small_relevant_number_is_chosen_never_the_whole_history(conn):
    for i in range(10):
        add_example(conn, f"e{i}", domain=f"c{i}.com", company=f"Company{i}", tier="A" if i == 3 else "C")
    target = ImportedProspect(research_domain="new.com", name="New Co", tier="A", industry="Risk software")

    chosen = examples.select(conn, target)

    assert len(chosen) == examples.DEFAULT_MAX_EXAMPLES == 2
    assert chosen[0].item_id == "e3"                                      # same tier ranks first
    assert len(examples.select(conn, target, k=99)) == examples.HARD_MAX_EXAMPLES == 3
    assert examples.select(conn, target, k=0) == []


def test_a_recorded_positive_reply_outranks_relevance_but_sent_does_not(conn):
    add_example(conn, "same_tier_sent", domain="a.com", company="A", tier="A", stage="sent", sent_days_ago=30)
    add_example(conn, "won", domain="b.com", company="B", tier="C", stage="replied", sent_days_ago=30, positive=True)
    chosen = examples.select(conn, ImportedProspect(research_domain="new.com", name="New", tier="A"), k=1)
    assert [e.item_id for e in chosen] == ["won"]


def test_the_same_company_is_never_its_own_example(conn):
    add_example(conn, "self", domain="new.com", company="New Co")
    add_example(conn, "other", domain="other.com", company="Other")
    chosen = examples.select(conn, ImportedProspect(research_domain="new.com", name="New Co"))
    assert [e.item_id for e in chosen] == ["other"]


def test_an_example_with_a_claim_the_guide_has_not_confirmed_is_screened_out(conn):
    bad = RISK_BODY.replace("Hiring for that kind of role usually takes longer than a team expects.",
                            "We've placed hundreds of engineers and we guarantee results.")
    add_example(conn, "bad", domain="a.com", company="A", body=bad)
    add_example(conn, "good", domain="b.com", company="B")
    target = ImportedProspect(research_domain="new.com", name="New")

    assert {e.item_id for e in examples.select(conn, target, cfg=load_config())} == {"good"}
    assert {e.item_id for e in examples.select(conn, target)} == {"bad", "good"}      # without a cfg nothing is screened


# --- redaction ----------------------------------------------------------------------------------------------

def test_what_the_prompt_shows_has_no_company_contact_link_address_or_number(conn):
    add_example(conn, "e1")
    [ex] = examples.collect(conn)[0]

    subject, core = examples.shown_text(ex)
    block = examples.render_block([ex])

    for secret in ("Riskonnect", "riskonnect", "Priya", "Shah", "affan@careersourcegroup.com", "https://", "12 open", "12",
                   "Senior Backend Engineer", "September"):
        assert secret not in block, secret
    assert "[COMPANY]" in subject + core and "[N]" in core and "[EMAIL]" in core
    assert block.count("Hi [NAME],") == 1 and "[SIGNATURE]" in block
    assert "Alpharetta" not in block and "Affan Jan" not in block                 # the signature block is not copied
    assert "OTHER companies" in block and "not proof the wording works" in block
    assert examples.OUTCOME_LABEL[ex.outcome] in block


# --- the prompt ---------------------------------------------------------------------------------------------

def test_the_builder_puts_examples_in_the_guidance_and_logs_that_they_were_used(conn):
    add_example(conn, "e1")
    ctx = ContextBuilder(conn, load_config(), purpose="redraft", campaign_id="c1").for_prospect(northwind(), item_id="x")

    assert ctx is not None and "HUMAN-WRITTEN STYLE EXAMPLES" in ctx
    assert ctx.example_item_ids == ("e1",) and "Riskonnect" not in ctx
    summary = usage.summary(conn)
    assert summary["total_uses"] == 1 and summary["by_example"]["e1"]["uses"] == 1 and summary["by_purpose"] == {"redraft": 1}
    assert summary["recent"][0]["item_id"] == "x" and summary["recent"][0]["campaign_id"] == "c1"


def test_with_nothing_to_add_the_prompt_is_unchanged(conn, monkeypatch):
    assert learning_context_for(conn, load_config(), northwind(), purpose="redraft") is None
    m = Model(monkeypatch, answer())
    personalize.draft_message(load_config(), northwind(), learning_context=None)
    assert "HUMAN-WRITTEN" not in m.prompts[0] and "{{learning_context}}" not in m.prompts[0]
    assert usage.summary(conn)["total_uses"] == 0


def test_examples_can_be_switched_off(conn):
    add_example(conn, "e1")
    cfg = load_config()
    cfg.raw["personalization"]["learning"] = {"examples": {"enabled": False}}
    assert learning_context_for(conn, cfg, northwind(), purpose="redraft") is None


def test_gemini_sees_the_example_and_the_companys_own_facts_but_none_of_the_other_companys(conn, monkeypatch):
    add_example(conn, "e1")
    m = Model(monkeypatch, answer())
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")

    personalize.draft_message(load_config(), northwind(), learning_context=ctx)

    prompt = m.prompts[0]
    assert "HUMAN-WRITTEN STYLE EXAMPLES" in prompt and "Example 1 [approved for sending; not sent yet (style only)]" in prompt
    assert "Northwind builds route-optimization software" in prompt                    # this company's facts
    for other in ("Riskonnect", "riskonnect.com", "Priya", "Shah", "Senior Backend Engineer", "September"):
        assert other not in prompt, other                                              # names, roles and dates are masked
    assert prompt.index("# FACT SHEET") < prompt.index("HUMAN-WRITTEN STYLE EXAMPLES")   # facts first, examples are guidance


def test_a_draft_that_names_the_examples_company_is_failed_and_repaired(conn, monkeypatch):
    add_example(conn, "e1")
    leaky = MIDDLE.replace("Northwind has", "Riskonnect and Northwind have")
    m = Model(monkeypatch, answer(body=leaky), answer())
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")

    result = personalize.draft_message(load_config(), northwind(), learning_context=ctx)

    assert len(m.prompts) == 2 and "FIX THESE PROBLEMS" in m.prompts[1] and "example" in m.prompts[1].lower()
    assert "Riskonnect" not in result.body and result.repaired is True
    assert not result.quality.has("example_copied")


def test_a_draft_that_keeps_leaking_is_kept_with_the_problem_attached_not_hidden(conn, monkeypatch):
    add_example(conn, "e1")
    leaky = MIDDLE.replace("Northwind has", "Riskonnect has")
    Model(monkeypatch, answer(body=leaky))
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")

    result = personalize.draft_message(load_config(), northwind(), learning_context=ctx)

    assert result.quality.has("example_copied")
    assert any(i.severity == "error" and "Riskonnect".lower() in i.detail.lower() for i in result.quality.issues)


def test_copying_a_long_run_of_an_examples_words_is_caught(conn, monkeypatch):
    add_example(conn, "e1")
    [ex] = examples.collect(conn)[0]
    copied = " ".join(examples.shown_text(ex)[1].split()[:14])
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")
    issues = examples.leak_issues("Subject", f"Hi Dana,\n\n{copied} and more.\n\nBest,\n{SIG}", ctx, northwind())
    assert issues and issues[0].code == "example_copied" and "words" in issues[0].detail


def test_a_name_the_new_company_genuinely_shares_is_not_a_leak(conn):
    add_example(conn, "e1", contact="Dana Whitfield")
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")          # Northwind's contact is Dana Lee
    assert "dana" in ctx.leak_names
    assert examples.leak_issues("Hi", "Hi Dana,\n\nA fresh message about Northwind.\n\nBest,\n" + SIG, ctx, northwind()) == []


def test_a_plain_string_context_finds_no_leaks(conn):
    assert examples.leak_issues("s", "Riskonnect", "just a string", northwind()) == []
    assert examples.leak_issues("s", "Riskonnect", None, northwind()) == []


# --- the insight lines Gemini reads --------------------------------------------------------------------------

def _insight(**kw):
    base = dict(pattern_key="k", pattern_label="L", category="cta", description="Emails differ.", evidence_count=40,
                confidence="medium", status="active")
    base.update(kw)
    return LearningInsight(**base)


def test_an_outcome_insight_says_which_side_did_better_and_that_it_is_only_a_correlation():
    line = render_insight_line(_insight(metric_comparison={
        "group_a": {"label": "Shorter CTA", "reply_rate": 4.0, "n": 20}, "group_b": {"label": "Longer CTA", "reply_rate": 15.0, "n": 25}}))
    assert '"Longer CTA" had a higher reply rate (15.0% of 25)' in line and '"Shorter CTA" (4.0% of 20)' in line
    assert "observed correlation, not a proven cause" in line
    assert "caus" not in line.replace("not a proven cause", "")


def test_an_editing_habit_says_what_reviewers_do_and_that_it_was_not_checked_against_replies():
    line = render_insight_line(_insight(
        description="63.0% of human edits shorten the call-to-action.", metric_comparison={"matching": 19, "total": 30, "pct": 63.0}))
    assert "63.0% of human edits shorten" in line and "not validated against replies" in line


def test_masking_keeps_the_shape_of_a_sentence_and_only_hides_what_could_belong_to_another_company():
    masked = examples.mask_proper_nouns("Great team. We hired a Senior Backend Engineer in Atlanta last March, and CSG can help. I think so.")
    assert masked == "Great team. We hired a [X] in [X] last [X], and CSG can help. I think so."


def test_a_team_label_used_as_a_contact_does_not_make_common_words_redaction_or_leak_terms(conn):
    """A real case: the contact field held 'Florence Healthcare Talent Acquisition Team'. 'talent' and 'acquisition' are
    words every CSG email uses; treating them as another company's name would mask them and fail ordinary drafts."""
    names = examples.name_variants("Florence Healthcare", "florencehc.com", "Florence Healthcare Talent Acquisition Team")
    assert {"florence healthcare", "florence", "florencehc", "florencehc.com"} <= names
    assert not names & {"talent", "acquisition", "team", "healthcare"}
    assert examples.name_variants("Acme", "acme.com", "Priya Shah") >= {"priya", "shah", "priya shah"}
    assert examples.name_variants("Talent Global Inc", "tg.com", "") .isdisjoint({"talent", "global"})


def test_an_ordinary_draft_about_talent_is_not_flagged_as_copying_an_example_from_a_team_contact(conn):
    add_example(conn, "e1", company="Florence Healthcare", domain="florencehc.com", contact="Florence Healthcare Talent Acquisition Team")
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft")
    body = "Hi Dana,\n\nNorthwind is hiring platform talent in Austin, and talent acquisition for that is hard.\n\nBest,\n" + SIG
    assert examples.leak_issues("Platform talent", body, ctx, northwind()) == []


def test_the_senders_own_name_is_not_masked_as_another_companys():
    assert examples.mask_proper_nouns("We started. At Career Source Group, we help teams. Contact Acme Group today.") == \
        "We started. At Career Source Group, we help teams. Contact [X] Group today."
