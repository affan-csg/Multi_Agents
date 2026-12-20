"""The whole loop, end to end: a person edits emails through the API -> the originals and the edits are captured ->
the analysis finds the recurring habit -> the guidance reaches Gemini's prompt -> the usage log and the Dashboard routes
say so. And what the loop must NOT claim."""

from __future__ import annotations

import copy

from test_drafting_v2 import Model, answer, prospect as northwind

from outreach import api, db, personalize
from outreach.config import load_config
from outreach.learning import feedback_routes as routes
from outreach.learning import snapshots
from outreach.learning.context import learning_context_for, select_insights
from outreach.models import Campaign, ImportedProspect, OutreachItem

SIG = personalize._sender_signature(load_config())
AI_BODY = ("Hi Sam,\n\nI hope this finds you well. I wanted to reach out because {co} is growing quickly and we are a leading "
           "provider of world-class staffing solutions that help companies like yours scale their engineering teams with top "
           "talent. CSG is a US talent delivery firm specialised in technology and AI hiring, and we offer direct hire, "
           "contract and contract-to-hire models. We would love to explore how we can support your hiring goals this year "
           f"and beyond.\n\nLet me know if you would be open to scheduling a call to discuss further.\n\nBest,\n{SIG}")
HUMAN_BODY = ("Hi Sam,\n\nI saw {co} is hiring a platform engineer. Are you the right person to talk to about that role, or "
              f"is someone else closer to it?\n\nBest,\n{SIG}")
N = 22


def seed(conn, monkeypatch, n=N):
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="GA", research_run_id="run1"))
    for i in range(n):
        domain = f"co{i}.com"
        db.upsert_prospect(conn, ImportedProspect(
            research_domain=domain, name=f"Co{i}", tier="B", contact_name="Sam", contact_email=f"sam@{domain}",
            raw_prospect={"contacts": [{"email": f"sam@{domain}", "verification": "valid"}]}))
        db.create_item(conn, OutreachItem(
            item_id=f"i{i}", campaign_id="camp1", research_domain=domain, stage="needs_review", personalized_from="pain_summary",
            subject="A very long subject line about staffing and recruiting solutions", body=AI_BODY.format(co=f"Co{i}"),
            to_email=f"sam@{domain}"))
        snapshots.capture(conn, f"i{i}", snapshots.AI_DRAFT, source="campaign_creation")


def edit_all(n=N):
    for i in range(n):
        api.save_draft(f"i{i}", api.DraftRequest(subject="Platform hiring", body=HUMAN_BODY.format(co=f"Co{i}")))


def test_the_edits_flow_from_capture_to_insight_to_prompt_to_usage_log(conn, monkeypatch):
    seed(conn, monkeypatch)

    # 1. capture: the person edits through the API (nothing is approved or sent)
    edit_all()
    assert len(snapshots.list_snapshots(conn, kind="human_edit")) == N
    assert len(snapshots.list_snapshots(conn, kind="ai_draft")) == N
    assert {db.get_item(conn, f"i{i}").stage for i in range(N)} == {"needs_review"}

    # 2. analysis -> 3. the prompt
    ctx = learning_context_for(conn, load_config(), northwind(), purpose="redraft", item_id="x")
    assert ctx is not None and ctx.insight_keys
    assert "Reviewers shorten the body in 100.0% of the AI drafts they changed (22 of 22 edits" in ctx
    assert "an editing habit, not validated against replies" in ctx
    assert any(k.startswith("edit_pattern:") for k in ctx.insight_keys)
    m = Model(monkeypatch, answer())
    personalize.draft_message(load_config(), northwind(), learning_context=ctx)
    assert "Reviewers shorten the body" in m.prompts[0]

    # 4. the usage log and the Dashboard routes say it reached the prompt
    usage = routes.feedback_prompt_usage()
    shorter = next(r for r in usage["insights"] if r["pattern_key"] == "edit_pattern:shorter_body")
    assert shorter["status"] == "active" and shorter["in_prompts_now"] is True and shorter["included_in_prompts"] >= 1
    assert "Reviewers shorten the body" in shorter["prompt_line"]
    assert usage["total_prompts_with_guidance"] >= 1 and "does not prove it changed the email" in usage["wording"]


def test_the_loop_does_not_claim_a_reply_rate_effect_it_has_no_data_for(conn, monkeypatch):
    seed(conn, monkeypatch)
    edit_all()
    select_insights(conn)                                              # recompute

    patterns = routes.feedback_patterns()

    assert patterns["edit_pairs"] == N and patterns["enough_edits_to_generalise"] is True
    assert patterns["edited_vs_unedited"]["comparable"] is False
    assert "Not enough to compare yet" in patterns["edited_vs_unedited"]["statement"]
    assert patterns["edited_vs_unedited"]["edited"]["n"] == 0                        # nothing is sent, so nothing has an outcome
    outcome_insights = [i for i in routes.feedback_prompt_usage()["insights"] if i["pattern_key"].startswith("edit_outcome:")
                        or i["pattern_key"] == "human_edited_vs_ai_only"]
    assert outcome_insights == [] or all(not i["in_prompts_now"] for i in outcome_insights)


def test_the_dashboard_routes_never_write(conn, monkeypatch):
    seed(conn, monkeypatch)
    edit_all()
    select_insights(conn)
    before = copy.deepcopy(conn.tables)

    routes.feedback_overview()
    routes.feedback_items()
    routes.feedback_item("i0")
    routes.feedback_patterns()
    routes.feedback_examples()
    routes.feedback_prompt_usage()

    assert conn.tables == before


def test_the_overview_counts_what_was_captured_and_what_could_not_be_concluded(conn, monkeypatch):
    seed(conn, monkeypatch)
    edit_all()

    overview = routes.feedback_overview()

    cap = overview["capture"]
    assert overview["migration"]["applied"] is True
    assert cap["items_with_original_ai"] == N and cap["items_with_typed_edit"] == N and cap["comparable_edit_pairs"] == N
    assert cap["items_sent_recorded"] == 0 and cap["capture_failures"] == 0
    assert overview["outcomes"]["sent"] == 0 and overview["outcomes"]["mature"] == 0
    assert overview["examples"]["eligible"] == N and overview["examples"]["with_positive_reply"] == 0
    assert overview["examples"]["style_only"] == N and overview["examples"]["max_per_prompt"] == 2
    assert overview["thresholds"]["min_edits_for_pattern"] == 20 and overview["thresholds"]["maturity_days"] == 7


def test_one_emails_lifecycle_shows_the_ai_draft_beside_the_edit_and_what_changed(conn, monkeypatch):
    seed(conn, monkeypatch, n=2)
    edit_all(n=2)

    view = routes.feedback_item("i0")

    assert [s["kind"] for s in view["snapshots"]] == ["ai_draft", "human_edit"]
    assert view["snapshots"][0]["body"].startswith("Hi Sam,\n\nI hope this finds you well") and "right person" in view["snapshots"][1]["body"]
    assert view["compared"] == {"before": view["snapshots"][0]["snapshot_id"], "after": view["snapshots"][1]["snapshot_id"]}
    assert {"shorter_body", "cta_becomes_question", "opening_rewritten"} <= {p["pattern_key"] for p in view["detected_patterns"]}
    assert view["notes"] == [] and view["lineage"] == "edited"


def test_an_email_edited_before_drafts_were_kept_says_the_original_is_missing(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.upsert_prospect(conn, ImportedProspect(research_domain="old.com", name="Old", contact_email="a@old.com"))
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="GA", research_run_id="run1"))
    db.create_item(conn, OutreachItem(item_id="o1", campaign_id="camp1", research_domain="old.com", stage="needs_review",
                                      subject="s", body=HUMAN_BODY.format(co="Old"), personalized_from="manual_edit"))
    snapshots.record_snapshot(conn, item_id="o1", campaign_id="camp1", research_domain="old.com", kind=snapshots.HUMAN_EDIT,
                              source="backfill", subject="s", body=HUMAN_BODY.format(co="Old"), backfilled=True,
                              original_ai_available=False)

    view = routes.feedback_item("o1")

    assert view["compared"] is None and view["detected_patterns"] == []
    assert any("original AI draft was not recorded" in n and "nothing has been reconstructed" in n for n in view["notes"])


def test_without_the_migration_the_views_say_so_instead_of_failing(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(snapshots, "table_available", lambda c: False)

    assert routes.feedback_overview()["migration"]["applied"] is False
    assert "017_draft_snapshots.sql" in routes.feedback_overview()["migration"]["message"]
    assert routes.feedback_patterns()["edit_pairs"] == 0
    assert routes.feedback_items() == []


def test_prompt_use_logging_without_its_table_warns_once_and_never_blocks_a_draft(conn, monkeypatch, caplog):
    import logging
    from outreach.learning import usage

    def insert(table, rows):
        raise db.SupabaseError(f'POST {table} -> 404: {{"code":"PGRST205","message":"Could not find the table \'public.{table}\'"}}')
    monkeypatch.setattr(conn, "insert", insert)

    with caplog.at_level(logging.WARNING, logger="outreach.learning"):
        first = usage.record_use(conn, purpose="redraft", insight_keys=("k",))
        second = usage.record_use(conn, purpose="redraft", insight_keys=("k",))

    assert first is False and second is False
    assert len([r for r in caplog.records if "learning_prompt_uses is missing" in r.getMessage()]) == 1
    assert usage.summary(conn)["total_uses"] == 0
