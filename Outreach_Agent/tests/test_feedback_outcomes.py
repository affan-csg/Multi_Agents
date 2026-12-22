"""Outcomes and insights: only SENT emails have an outcome, only sent emails old enough to have been answered enter a
rate, a reply is attributed to the exact item, and nothing is concluded from too little data."""

from __future__ import annotations

from datetime import timedelta

from outreach import db
from outreach.learning import db as learning_db
from outreach.learning import edit_insights, outcomes, snapshots, style
from outreach.learning.engine import recompute_insights
from outreach.learning.models import DraftVersion

LONG_AI = ("Hi Sam,\n\nI hope this finds you well. I wanted to reach out because Acme is growing quickly and we are a "
           "leading provider of world-class staffing solutions that help companies like yours scale their engineering "
           "teams with top talent. CSG is a US talent delivery firm specialised in technology and AI hiring, and we offer "
           "direct hire, contract and contract-to-hire models. We would love to explore how we can support your hiring "
           "goals this year and beyond.\n\nLet me know if you would be open to scheduling a call to discuss further.\n\n"
           "Best,\nAffan Jan\nCareer Source Group LLC")
SHORT_HUMAN = ("Hi Sam,\n\nI saw Acme is hiring a Platform Engineer in Austin. Are you the right person to talk to about "
               "that role, or is someone else closer to it?\n\nBest,\nAffan Jan\nCareer Source Group LLC")


def _now():
    return db.utcnow()


def _iso(delta_days):
    return (_now() - timedelta(days=delta_days)).isoformat()


def add_item(conn, item_id, *, stage="sent", sent_days_ago=30, domain=None, campaign="c1", replied=False, positive=False):
    conn.tables.setdefault("campaigns", [])
    if not any(c["campaign_id"] == campaign for c in conn.tables["campaigns"]):
        conn.tables["campaigns"].append({"campaign_id": campaign, "name": campaign})
    conn.tables.setdefault("outreach_items", []).append({
        "item_id": item_id, "campaign_id": campaign, "research_domain": domain or f"{item_id}.com", "stage": stage,
        "channel": "email", "subject": "s", "body": "b", "personalized_from": "pain_summary", "to_email": f"x@{item_id}.com",
        "sent_at": _iso(sent_days_ago) if sent_days_ago is not None else None, "created_at": _iso(40),
        "stage_updated_at": _iso(40), "followup_count": 0})
    if replied or positive:
        conn.tables.setdefault("conversation_messages", []).append({
            "message_id": f"m-{item_id}", "item_id": item_id, "direction": "inbound",
            "intent": "interested" if positive else "not_interested", "created_at": _iso(1)})


def snap(conn, item_id, kind, subject="s", body="b", *, backfilled=False, original=None, domain=None, campaign="c1"):
    return snapshots.record_snapshot(
        conn, item_id=item_id, campaign_id=campaign, research_domain=domain or f"{item_id}.com", kind=kind, source="test",
        subject=subject, body=body, backfilled=backfilled, original_ai_available=original)


def add_version(conn, item_id, **flags):
    learning_db.insert_draft_version(conn, DraftVersion(
        version_id=f"v-{item_id}", item_id=item_id, campaign_id="c1", source="revise", before_subject="a", before_body="b",
        after_subject="c", after_body="d", **flags))


# --- unsent drafts are not non-replies --------------------------------------------------------------------

def test_unsent_drafts_are_excluded_from_reply_rate_calculations(conn):
    for i in range(30):                                       # 30 sent a month ago: changed-opening ones reply more
        changed = i < 15
        replied = (i < 9) if changed else (i - 15 < 3)
        add_item(conn, f"sent{i}", replied=replied, positive=replied)
        add_version(conn, f"sent{i}", opening_changed=changed)
    for i in range(50):                                       # 50 drafts nobody has sent: they must not count as "no reply"
        add_item(conn, f"draft{i}", stage="needs_review" if i % 2 else "pending", sent_days_ago=None)
        add_version(conn, f"draft{i}", opening_changed=False)

    insights = {i.pattern_key: i for i in recompute_insights(conn)}

    opening = insights["opening_changed"]
    assert opening.evidence_count == 30                        # not 80
    assert opening.metric_comparison["group_b"]["n"] == 15     # the 50 unsent drafts are not in "opening unchanged"
    assert opening.metric_comparison["group_a"]["reply_rate"] == 60.0 and opening.metric_comparison["group_b"]["reply_rate"] == 20.0
    assert opening.status == "active"
    assert all(v.outcome_replied is None for v in learning_db.list_draft_versions(conn) if v.item_id.startswith("draft"))


def test_a_sent_email_is_only_compared_once_it_has_had_time_to_be_answered(conn):
    add_item(conn, "old", sent_days_ago=learning_db.MATURITY_DAYS + 1)
    add_item(conn, "young", sent_days_ago=2)
    add_item(conn, "draft", stage="needs_review", sent_days_ago=None)

    assert learning_db.comparable_item_ids(conn) == {"old"}


def test_young_sent_emails_are_listed_but_stay_out_of_every_rate(conn):
    add_item(conn, "young", sent_days_ago=2, replied=True, positive=True)
    add_item(conn, "old", sent_days_ago=20)
    snap(conn, "young", snapshots.AI_DRAFT)
    snap(conn, "old", snapshots.AI_DRAFT)

    summary = outcomes.summarize(outcomes.sent_cohort(conn))

    assert summary["sent"] == 2 and summary["mature"] == 1 and summary["waiting_to_mature"] == 1
    assert summary["positive_so_far"] == 1                                   # shown as a fact ...
    assert summary["mature_overall"]["n"] == 1 and summary["mature_overall"]["positive"] == 0   # ... but not in a rate


def test_being_sent_is_not_success(conn):
    for i in range(5):
        add_item(conn, f"s{i}", sent_days_ago=30)
        snap(conn, f"s{i}", snapshots.AI_DRAFT)

    summary = outcomes.summarize(outcomes.sent_cohort(conn))

    assert summary["mature_overall"]["n"] == 5
    assert summary["mature_overall"]["positive"] == 0 and summary["mature_overall"]["replied"] == 0
    assert summary["mature_overall"]["positive_rate"] == 0.0


def test_the_built_in_test_campaigns_fixtures_are_not_evidence(conn):
    add_item(conn, "fixture", domain="test-pending.csg-internal.invalid", positive=True)
    add_item(conn, "real", sent_days_ago=30)
    assert learning_db.comparable_item_ids(conn) == {"real"}
    assert [r["item_id"] for r in outcomes.sent_cohort(conn)] == ["real"]


def test_bounced_items_are_not_counted_as_non_replies(conn):
    """A bounced delivery was never read by a human, so it says nothing about
    the draft. It must stay out of the reply-rate denominator exactly as an
    unsent draft does -- otherwise a bad address would drag every rate down."""
    add_item(conn, "bounced", stage="bounced", sent_days_ago=30)
    add_item(conn, "real", sent_days_ago=30)
    assert learning_db.comparable_item_ids(conn) == {"real"}


# --- reply attribution -------------------------------------------------------------------------------------

def test_a_reply_is_attributed_to_the_item_and_the_exact_text_that_was_sent(conn):
    add_item(conn, "a", positive=True)
    add_item(conn, "b")
    sent_a = snap(conn, "a", snapshots.SENT, "Subject A", "Body A")
    snap(conn, "b", snapshots.SENT, "Subject B", "Body B")

    rows = {r["item_id"]: r for r in outcomes.sent_cohort(conn)}

    assert rows["a"]["positive"] is True and rows["a"]["sent_snapshot_id"] == sent_a
    assert rows["b"]["replied"] is False and rows["b"]["positive"] is False


def test_a_card_in_a_reply_stage_counts_as_answered_even_without_the_message_row(conn):
    add_item(conn, "declined", stage="not_interested")
    add_item(conn, "booked", stage="booked")
    add_item(conn, "quiet", stage="sent")
    summary = learning_db.outreach_outcome_summary(conn, ["declined", "booked", "quiet"])

    assert summary["declined"]["replied"] is True and summary["declined"]["positive_reply"] is False
    assert summary["declined"]["failed"] is True
    assert summary["booked"]["positive_reply"] is True and summary["booked"]["booked"] is True
    assert summary["quiet"]["replied"] is False


def test_lineage_separates_edited_unedited_and_unknown(conn):
    add_item(conn, "edited"); snap(conn, "edited", snapshots.AI_DRAFT); snap(conn, "edited", snapshots.HUMAN_EDIT, "e", "e")
    add_item(conn, "plain"); snap(conn, "plain", snapshots.AI_DRAFT, backfilled=True, original=False)
    add_item(conn, "legacy")                                         # sent before snapshots existed: nothing recorded

    rows = {r["item_id"]: r["lineage"] for r in outcomes.sent_cohort(conn)}

    assert rows == {"edited": outcomes.EDITED, "plain": outcomes.UNEDITED, "legacy": outcomes.UNKNOWN}
    grouped = outcomes.summarize(outcomes.sent_cohort(conn))["mature_by_lineage"]
    assert (grouped["edited"]["n"], grouped["unedited_ai"]["n"], grouped["unknown"]["n"]) == (1, 1, 1)


# --- thresholds: nothing is concluded from too little data -----------------------------------------------

def _edited_vs_plain(conn, n_edited, n_plain, replies_edited, replies_plain):
    for i in range(n_edited):
        add_item(conn, f"e{i}", replied=i < replies_edited, positive=i < replies_edited)
        snap(conn, f"e{i}", snapshots.AI_DRAFT, "x", LONG_AI)
        snap(conn, f"e{i}", snapshots.HUMAN_EDIT, "y", SHORT_HUMAN)
    for i in range(n_plain):
        add_item(conn, f"p{i}", replied=i < replies_plain, positive=i < replies_plain)
        snap(conn, f"p{i}", snapshots.AI_DRAFT, "x", LONG_AI, backfilled=True, original=False)


def _insight(conn, key):
    return next((i for i in recompute_insights(conn) if i.pattern_key == key), None)


def test_too_few_sent_emails_never_make_an_edited_vs_unedited_insight_active(conn):
    _edited_vs_plain(conn, 9, 9, 8, 1)                               # a huge gap, but only 18 emails and groups under 10
    insight = _insight(conn, "human_edited_vs_ai_only")
    assert insight is not None and insight.status == "insufficient_data"


def test_edited_vs_unedited_becomes_active_only_with_enough_emails_in_each_group(conn):
    _edited_vs_plain(conn, 15, 15, 9, 3)
    insight = _insight(conn, "human_edited_vs_ai_only")

    assert insight.status == "active" and insight.evidence_count == 30
    assert insight.metric_comparison["group_a"] == {"label": "Human-edited", "reply_rate": 60.0, "n": 15}
    assert insight.metric_comparison["group_b"]["reply_rate"] == 20.0
    assert insight.category == "edit_vs_unedited"


def test_a_tiny_gap_is_noise_not_a_pattern(conn):
    _edited_vs_plain(conn, 40, 40, 4, 4)
    assert _insight(conn, "human_edited_vs_ai_only").status == "insufficient_data"


def test_a_pattern_in_every_edit_is_still_too_few_edits_below_twenty(conn):
    for i in range(19):
        add_item(conn, f"e{i}", sent_days_ago=None, stage="needs_review")
        snap(conn, f"e{i}", snapshots.AI_DRAFT, "x", LONG_AI)
        snap(conn, f"e{i}", snapshots.HUMAN_EDIT, "y", SHORT_HUMAN)
    table = {r["pattern_key"]: r for r in edit_insights.pattern_table(edit_insights.edit_pairs(conn, snapshots.by_item(snapshots.list_snapshots(conn))))}

    assert table["shorter_body"]["count"] == 19 and table["shorter_body"]["pct"] == 100.0
    assert table["shorter_body"]["status"] == "insufficient_data" and table["shorter_body"]["confidence"] is None


def test_twenty_edits_make_a_recurring_habit_active_and_a_rare_one_not(conn):
    for i in range(20):
        add_item(conn, f"e{i}", sent_days_ago=None, stage="needs_review")
        snap(conn, f"e{i}", snapshots.AI_DRAFT, "x", LONG_AI)
        # every edit shortens the body; only 2 of 20 also rewrite the sign-off
        snap(conn, f"e{i}", snapshots.HUMAN_EDIT, "y", SHORT_HUMAN.replace("Best,", "Cheers,") if i < 2 else SHORT_HUMAN)
    pairs = edit_insights.edit_pairs(conn, snapshots.by_item(snapshots.list_snapshots(conn)))
    table = {r["pattern_key"]: r for r in edit_insights.pattern_table(pairs)}

    assert table["shorter_body"]["status"] == "active" and table["shorter_body"]["confidence"] == "low"
    assert table["stock_phrases_removed"]["status"] == "active"
    assert table["closing_rewritten"]["pct"] == 10.0 and table["closing_rewritten"]["status"] == "not_recurring"
    keys = {i.pattern_key: i for i in recompute_insights(conn)}
    habit = keys["edit_pattern:shorter_body"]
    assert habit.status == "active" and habit.metric_comparison["kind"] == "editing_habit"
    assert "not validated against replies" in habit.description


def test_the_pairs_compare_the_original_ai_draft_with_the_persons_text_and_name_what_changed(conn):
    add_item(conn, "x")
    snap(conn, "x", snapshots.AI_DRAFT, "A long subject line about everything", LONG_AI)
    snap(conn, "x", snapshots.HUMAN_EDIT, "Short one", SHORT_HUMAN)
    pairs = edit_insights.edit_pairs(conn, snapshots.by_item(snapshots.list_snapshots(conn)))

    assert len(pairs) == 1
    flags = pairs[0]["flags"]
    assert flags["shorter_body"] and flags["shorter_subject"] and flags["opening_rewritten"]
    assert flags["cta_becomes_question"] and flags["value_prop_trimmed"] and flags["stock_phrases_removed"]
    assert not flags["longer_body"]


def test_a_backfilled_stand_in_is_never_paired_as_if_it_were_the_original(conn):
    add_item(conn, "x")
    snap(conn, "x", snapshots.HUMAN_EDIT, "y", SHORT_HUMAN, backfilled=True, original=False)
    assert edit_insights.edit_pairs(conn, snapshots.by_item(snapshots.list_snapshots(conn))) == []


def test_a_model_redraft_after_a_persons_edit_is_not_a_human_pair(conn):
    add_item(conn, "x")
    snap(conn, "x", snapshots.AI_DRAFT, "a", LONG_AI)
    snap(conn, "x", snapshots.HUMAN_EDIT, "b", SHORT_HUMAN)
    snap(conn, "x", snapshots.AI_DRAFT, "c", LONG_AI + " again")                # the model wrote over the person's text
    assert snapshots.edit_pair(snapshots.list_snapshots(conn, item_id="x")) is None


def test_the_summary_features_describe_style_without_claiming_a_result():
    rows = [style.features("Short", SHORT_HUMAN), style.features("A much longer subject here", LONG_AI)]
    summary = style.summarize(rows)
    assert summary["n"] == 2 and summary["pct_cta_question"] == 50.0 and summary["avg_words"] > 20
