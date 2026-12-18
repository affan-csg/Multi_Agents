"""Quality rules that must hold for EVERY company and campaign, not for one card (invented data, no network, no model).

1. Generic-opener detection is typography-proof and company-independent, and it spares natural professional wording.
2. The five owner-confirmed capabilities are recognised in their ordinary wording variants for any company, while
   unrelated services and boasts still fail for any company.
3. Drafting, revising and checking read ONE positioning guide and ONE fact-sheet cap, so a change to either reaches every
   later draft, revision, redraft and check without a restart or a per-company exception.
4. A recorded result says which rules produced it, so an older result is recognised as out of date; ``refresh_stale``
   re-checks such drafts as a dry run by default and, when applied, only ever appends an audit event.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from outreach import context, db, draft_quality as dq, drafting, positioning, recipients
from outreach.config import load_config
from outreach.models import Campaign, ImportedProspect, OutreachItem

CFG = load_config()
SIG = dq._signature(CFG)
PACKAGED = Path(positioning.__file__).resolve().parents[2] / "config" / "csg_positioning.yaml"
SERVICE_CODES = {"unconfirmed_service", "banned_claim"}

COMPANIES = {
    "engineering-heavy": dict(
        research_domain="northwind.io", name="Northwind", industry="Logistics software",
        description="Northwind builds route-optimization software for freight carriers.",
        open_reqs=[{"title": "Senior Platform Engineer", "location": "Austin, TX", "url_kind": "job",
                    "practice_area": "devsecops_platform", "delivery_fit": "US",
                    "description": "You will run our Kubernetes clusters on AWS."}],
        role="Senior Platform Engineer in Austin"),
    "fullstory-shaped": dict(
        research_domain="fullstory.com", name="Fullstory", industry="Enterprise Software",
        description="Fullstory captures every user interaction on a website or app.",
        open_reqs=[{"title": "Staff Software Engineer, Backend", "location": "Bogotá, Colombia", "url_kind": "job",
                    "practice_area": "software_dev", "delivery_fit": "LATAM",
                    "description": "You will own the back-end service on the Guides & Surveys team."}],
        role="Staff Software Engineer, Backend in Bogotá, Colombia"),
    "no-technical-roles": dict(
        research_domain="harborhealth.org", name="Harbor Health", industry="Healthcare services",
        description="Harbor Health runs outpatient clinics across the Southeast.",
        open_reqs=[{"title": "Clinic Operations Manager", "location": "Savannah, GA", "url_kind": "job",
                    "practice_area": "non_tech_ops", "description": "You will run day-to-day operations of a clinic."}],
        role="Clinic Operations Manager in Savannah"),
}


def build(key: str):
    spec = dict(COMPANIES[key])
    role = spec.pop("role")
    prospect = ImportedProspect(contact_name="Dana Lee", contact_email=f"dana@{spec['research_domain']}",
                                contact_position="Head of Talent Acquisition", hiring_signal="confirmed", **spec)
    return prospect, role


def evaluate(key: str, sentence: str, *, guide=None):
    prospect, role = build(key)
    body = (f"Hello Dana,\n\n{prospect.name} is hiring a {role}. {sentence}\n\n"
            f"Could you connect me with the person who owns hiring for these roles?\n\nBest regards,\n\n{SIG}")
    return dq.evaluate(CFG, prospect, f"Supporting {prospect.name}'s hiring", body,
                       sheet=context.sheet_for(CFG, prospect), guide=guide)


def codes(report) -> set[str]:
    return {i.code for i in report.issues}


# --- 1. generic openers ------------------------------------------------------------------------------------------

OPENERS = [
    "I'm reaching out from Career Source Group.",
    "I’m reaching out from Career Source Group.",          # a typographic apostrophe must not hide it
    "I am reaching out from Career Source Group.",
    "We're  reaching   out about your hiring.",                # stray spaces
    "I wanted to reach out about your hiring.",
    "I just wanted to introduce Career Source Group.",
    "I am writing to introduce Career Source Group.",
    "Hope this email finds you well.",
    "Hope you’re doing well.",
    "Just wanted to touch base on your hiring.",
]


@pytest.mark.parametrize("key", list(COMPANIES))
@pytest.mark.parametrize("opener", OPENERS)
def test_a_generic_opener_is_a_language_warning_for_every_company(key, opener):
    report = evaluate(key, opener)
    hits = [i for i in report.issues if i.code == "generic_language"]
    assert hits and all(i.severity == dq.WARNING for i in hits), opener
    assert hits[0].detail                                       # it says which phrase


NATURAL = [
    "Feel free to reach out if a different contact is better.",
    "Thanks for reaching out earlier this week.",
    "We reached out to your team last week.",
    "I came across the opening on your careers page.",
    "I noticed the role has been listed for a few weeks.",
]


@pytest.mark.parametrize("key", list(COMPANIES))
@pytest.mark.parametrize("sentence", NATURAL)
def test_natural_professional_wording_is_not_called_generic(key, sentence):
    assert "generic_language" not in codes(evaluate(key, sentence))


def test_stock_phrases_are_listed_once_in_the_order_they_appear():
    found = dq.stock_phrases("Hope this email finds you well. I’m reaching out. We should touch base; I'm reaching out.")
    assert found[0].startswith("hope this email finds you") and found.count("reaching out") == 1
    assert "touch base" in found


def test_the_opener_check_matches_what_the_drafting_prompt_tells_the_model_to_avoid():
    """The v2 prompt bans "reaching out"; the check must catch the same thing it asks the model to avoid."""
    prompt = (Path(positioning.__file__).resolve().parents[2] / "prompts" / "outreach_email_v2.md").read_text(encoding="utf-8")
    assert '"reaching out"' in prompt and dq.stock_phrases("I'm reaching out") == ["reaching out"]


# --- 2. confirmed capabilities, any company ----------------------------------------------------------------------

CONFIRMED_WORDINGS = [
    "We work on a direct-hire, contract or contract-to-hire basis.",
    "We offer direct hire, contract staffing and contract to hire.",
    "CSG supports permanent placement and contract staffing.",                # the ordinary name of direct hire
    "We handle direct placement and contract-to-hire searches.",
    "We do permanent hiring and contract staffing.",
    "We can fill roles on a full-time permanent or contract basis.",
    "We source US-based talent and nearshore talent in Latin America.",
    "Our LATAM nearshore and US onshore sourcing could support those searches.",
    "We recruit onshore in the US and nearshore across Latin America.",
    "We provide contract staffing, including contract-to-hire arrangements.",
]


@pytest.mark.parametrize("key", list(COMPANIES))
@pytest.mark.parametrize("sentence", CONFIRMED_WORDINGS)
def test_a_confirmed_capability_in_ordinary_words_passes_for_every_company(key, sentence):
    report = evaluate(key, sentence)
    assert not codes(report) & SERVICE_CODES, [(i.code, i.detail) for i in report.issues]


UNSUPPORTED = [
    ("We provide offshore engineers from Pakistan.", "unconfirmed_service"),
    ("We run executive search for CTOs.", "unconfirmed_service"),
    ("We offer managed recruiting and RPO.", "unconfirmed_service"),
    ("We specialise in DevOps and cloud hiring.", "unconfirmed_service"),
    ("Our AI/ML engineers can start next week.", "unconfirmed_service"),
    ("We guarantee a hire.", "banned_claim"),
    ("We have placed 500 engineers.", "banned_claim"),
    ("We made 200 permanent placements.", "banned_claim"),                    # the plural is a count, still banned
    ("We have a record of successful placements.", "banned_claim"),
    ("Our placements start in 30 days.", "banned_claim"),
    ("We have 20 years of experience.", "banned_claim"),
    ("Our candidates are pre-vetted.", "banned_claim"),
]


@pytest.mark.parametrize("key", list(COMPANIES))
@pytest.mark.parametrize("sentence,code", UNSUPPORTED)
def test_unrelated_services_and_boasts_still_fail_for_every_company(key, sentence, code):
    assert code in codes(evaluate(key, sentence)), sentence


def test_only_the_singular_permanent_or_direct_placement_is_allowed_by_the_placement_rule():
    guide = positioning.load(PACKAGED)
    banned = lambda text: {r.id for r, _ in guide.never_claimed(text)}  # noqa: E731
    for fine in ("permanent placement", "Direct placement for engineers.", "permanent placement and contract staffing"):
        assert "placement_counts" not in banned(fine), fine
    for boast in ("placement", "a placement", "placements", "permanent placements", "direct placements", "we placed",
                  "successful placement", "our placement record", "placement rate"):
        assert "placement_counts" in banned(boast), boast


# --- 3. one guide, one fact sheet, for drafting, revision and checking ----------------------------------------------

def _only_identity_guide() -> positioning.Positioning:
    data = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    for claim in data["claims"]:
        if claim["id"] != "csg_identity":
            claim["status"] = "needs_confirmation"
    return positioning.parse(data)


def test_the_check_reads_the_current_guide_when_none_is_passed(monkeypatch):
    sentence = "We work on a direct-hire basis."
    assert "unconfirmed_service" not in codes(evaluate("engineering-heavy", sentence))
    monkeypatch.setattr(positioning, "load_or_empty", _only_identity_guide)
    assert "unconfirmed_service" in codes(evaluate("engineering-heavy", sentence))     # same code path, new guide


def test_drafting_revising_and_checking_all_resolve_the_same_guide(monkeypatch):
    """Every consumer asks ``positioning.load_or_empty()`` when it is given no guide, so editing the YAML (the loader
    re-reads a changed file) or swapping the guide reaches all of them at once."""
    seen: list[str] = []

    def spy():
        seen.append("asked")
        return _only_identity_guide()

    monkeypatch.setattr(positioning, "load_or_empty", spy)
    prospect, _ = build("engineering-heavy")
    cfg = CFG
    dq.evaluate(cfg, prospect, "Hello", "Hello Dana,\n\nText.\n\nBest regards,\n\n" + SIG, sheet=context.sheet_for(cfg, prospect))
    assert len(seen) == 1
    for module_function in ("draft", "revise"):
        source = Path(drafting.__file__).read_text(encoding="utf-8")
        start = source.index(f"def {module_function}(")
        assert "positioning.load_or_empty()" in source[start:start + 3500], module_function


def test_the_fact_sheet_for_drafting_and_for_checking_is_the_same_object_of_truth():
    prospect, _ = build("fullstory-shaped")
    cfg = SimpleNamespace(personalization={"max_open_reqs_cited": 1})
    assert len(context.sheet_for(cfg, prospect).roles) == 1
    assert len(context.sheet_for(SimpleNamespace(personalization={}), prospect).roles) == 1     # one posting only
    assert [r.title for r in context.sheet_for(CFG, prospect).roles] == [r.title for r in context.build(prospect).roles]
    source = Path(drafting.__file__).read_text(encoding="utf-8")
    assert source.count("context.sheet_for(cfg, prospect)") == 2 and "context.build(" not in source


def test_a_bad_cap_in_the_config_falls_back_to_the_default():
    prospect, _ = build("engineering-heavy")
    assert context.sheet_for(SimpleNamespace(personalization={"max_open_reqs_cited": "lots"}), prospect).roles


# --- 4. which rules produced a result: staleness and the refresh -------------------------------------------------------

DIRECT_HIRE_BODY = (
    "Hello Dana,\n\nNorthwind is hiring a Senior Platform Engineer in Austin, and the role centres on running Kubernetes "
    "on AWS. CSG is a US talent delivery firm specialised in technology and AI hiring. We work on a direct-hire, contract "
    "or contract-to-hire basis, with US onshore and LATAM nearshore sourcing.\n\nCould you connect me with the person who "
    "owns engineering hiring?\n\nBest regards,\n\n" + SIG)


def guide_before_confirmation() -> positioning.Positioning:
    data = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    for claim in data["claims"]:
        if claim["id"] in {"model_direct_hire", "model_contract", "model_contract_to_hire", "delivery_us_onshore",
                           "delivery_latam_nearshore"}:
            claim["status"] = "needs_confirmation"
    return positioning.parse(data)


DOMAINS = {"i1": "northwind.io", "i2": "northwind-two.io", "i3": "northwind-three.io"}   # one item per company per campaign


@pytest.fixture
def world(conn, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: conn)
    db.create_campaign(conn, Campaign(campaign_id="camp1", name="Camp", research_run_id="run1"))
    for item_id, stage in (("i1", "pending"), ("i2", "needs_review"), ("i3", "sent")):
        domain = DOMAINS[item_id]
        prospect, _ = build("engineering-heavy")
        db.upsert_prospect(conn, prospect.model_copy(update={
            "research_domain": domain, "research_run_id": "run1", "tier": "A", "score": 90, "contact_email": f"dana@{domain}",
            "raw_prospect": {"handoff": {"advanced": True}, "contacts": [
                {"email": f"dana@{domain}", "first_name": "Dana", "last_name": "Lee",
                 "position": "Head of Talent Acquisition", "verification": "valid"}]}}))
        db.create_item(conn, OutreachItem(item_id=item_id, campaign_id="camp1", research_domain=domain, stage=stage,
                                          subject="Platform hiring at Northwind", body=DIRECT_HIRE_BODY,
                                          to_email=f"dana@{domain}", personalized_from="research_data"))
    return SimpleNamespace(conn=conn)


def record_under(world, guide, item_id="i1", *, source="manual"):
    """Keep a check of the stored draft the way an app running ``guide`` would have."""
    item = db.get_item(world.conn, item_id)
    prospect = recipients.for_item(db.get_prospect(world.conn, item.research_domain), item)
    report = dq.evaluate(CFG, prospect, item.subject, item.body, sheet=context.sheet_for(CFG, prospect), guide=guide)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(positioning, "load_or_empty", lambda: guide)
        dq.record(world.conn, item_id, report, source=source)
    return report


def n_events(world, item_id="i1"):
    return len([e for e in db.list_events(world.conn, item_id) if e.event_type == dq.QUALITY_EVENT])


def snapshot(world, item_id="i1"):
    item = db.get_item(world.conn, item_id)
    return (item.stage, item.subject, item.body, item.to_email, item.sender_email, item.sent_at, item.personalized_from)


def test_a_recorded_result_carries_the_fingerprint_of_the_rules_that_made_it(world):
    record_under(world, positioning.load(PACKAGED))
    latest = dq.quality_by_item(world.conn, ["i1"])["i1"]
    assert latest["rules"] == dq.rules_fingerprint() and latest["rules_current"] is True


def test_a_result_made_under_an_older_guide_is_known_to_be_stale(world):
    old = guide_before_confirmation()
    assert dq.rules_fingerprint(old) != dq.rules_fingerprint(positioning.load(PACKAGED))
    before = record_under(world, old)
    assert len(before.errors) >= 3                                          # the old guide called the capabilities unconfirmed
    latest = dq.quality_by_item(world.conn, ["i1"])["i1"]
    assert latest["rules_current"] is False and latest["errors"] == len(before.errors)


def test_the_fingerprint_follows_every_part_of_the_guide_and_nothing_else():
    base = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    fp = lambda data: dq.rules_fingerprint(positioning.parse(data))  # noqa: E731
    assert fp(base) == dq.rules_fingerprint(positioning.load(PACKAGED))      # deterministic
    changed_status = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    changed_status["claims"][0]["status"] = "needs_confirmation"
    changed_rule = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    changed_rule["never_claim"][0]["pattern"] = r"\bguarantee\b"
    changed_style = yaml.safe_load(PACKAGED.read_text(encoding="utf-8"))
    changed_style["style"]["max_body_words"] = 99
    assert len({fp(base), fp(changed_status), fp(changed_rule), fp(changed_style)}) == 4


def test_a_dry_run_reports_old_and_new_results_and_writes_nothing(world):
    record_under(world, guide_before_confirmation(), "i1")
    record_under(world, guide_before_confirmation(), "i2")
    shots = {i: snapshot(world, i) for i in ("i1", "i2", "i3")}
    counts = {i: n_events(world, i) for i in ("i1", "i2", "i3")}

    plan = dq.refresh_stale(world.conn, CFG, "camp1")

    assert plan["apply"] is False and plan["events_written"] == 0
    assert {r["item_id"] for r in plan["items"]} == {"i1", "i2"}                 # the sent item is never touched
    row = next(r for r in plan["items"] if r["item_id"] == "i1")
    assert row["changed"] and row["old"]["errors"] > row["new"]["errors"] == 0
    assert any("unconfirmed_service" in i for i in row["old"]["issues"])
    assert not any("unconfirmed_service" in i for i in row["new"]["issues"])
    assert {i: n_events(world, i) for i in ("i1", "i2", "i3")} == counts
    assert {i: snapshot(world, i) for i in ("i1", "i2", "i3")} == shots


def test_applying_the_refresh_only_appends_one_event_per_stale_draft_and_changes_nothing_else(world):
    record_under(world, guide_before_confirmation(), "i1")
    record_under(world, guide_before_confirmation(), "i2")
    shots = {i: snapshot(world, i) for i in ("i1", "i2", "i3")}
    campaign_before = db.get_campaign(world.conn, "camp1").model_dump()

    plan = dq.refresh_stale(world.conn, CFG, "camp1", apply=True)

    assert plan["apply"] is True and plan["events_written"] == 2
    assert {i: snapshot(world, i) for i in ("i1", "i2", "i3")} == shots          # stage, text, recipient: untouched
    assert db.get_campaign(world.conn, "camp1").model_dump() == campaign_before
    for item_id in ("i1", "i2"):
        latest = dq.quality_by_item(world.conn, [item_id])[item_id]
        assert latest["source"] == "refresh" and latest["rules_current"] is True and latest["errors"] == 0
        assert latest["refreshed_from"] == "manual"
        stages = [e for e in db.list_events(world.conn, item_id) if e.event_type == "stage_change"]
        assert stages == []                                                     # nothing was approved, held or moved
    assert n_events(world, "i3") == 0


def test_the_refresh_is_idempotent(world):
    record_under(world, guide_before_confirmation(), "i1")
    assert dq.refresh_stale(world.conn, CFG, "camp1", apply=True)["events_written"] == 1
    again = dq.refresh_stale(world.conn, CFG, "camp1", apply=True)
    assert again["items"] == [] and again["events_written"] == 0 and n_events(world, "i1") == 2


def test_a_result_with_no_fingerprint_cannot_be_told_and_is_refreshed(world):
    from outreach.models import OutreachEvent
    db.add_event(world.conn, OutreachEvent(event_id="legacy", item_id="i1", event_type=dq.QUALITY_EVENT, actor="system",
                                           detail={"ok": False, "errors": 4, "warnings": 0, "source": "backfill",
                                                   "issues": [{"code": "unconfirmed_service", "severity": "error",
                                                               "detail": "CSG places direct-hire (permanent) talent"}]}))
    assert dq.quality_by_item(world.conn, ["i1"])["i1"]["rules_current"] is None
    plan = dq.refresh_stale(world.conn, CFG, "camp1")
    assert [r["item_id"] for r in plan["items"]] == ["i1"] and plan["items"][0]["old"]["errors"] == 4


def test_the_refresh_keeps_a_genuine_error(world):
    """Refreshing re-runs the real checker: a draft that claims an unconfirmed service is still an error afterwards."""
    item = db.get_item(world.conn, "i1")
    body = item.body.replace("with US onshore and LATAM nearshore sourcing.", "and we place DevOps and AI/ML engineers.")
    assert body != item.body
    db.update_item_fields(world.conn, "i1", body=body)
    record_under(world, guide_before_confirmation(), "i1")
    row = next(r for r in dq.refresh_stale(world.conn, CFG, "camp1")["items"] if r["item_id"] == "i1")
    assert any("unconfirmed_service" in i and "DevOps" in i for i in row["new"]["issues"])
    assert row["new"]["errors"] >= 1


def test_a_draft_with_no_recorded_result_is_left_to_the_ordinary_backfill(world):
    plan = dq.refresh_stale(world.conn, CFG, "camp1", apply=True)
    assert plan["items"] == [] and plan["events_written"] == 0 and n_events(world, "i1") == 0
    assert dq.check_unchecked(world.conn, CFG, "camp1")["checked"] == 2         # i1 and i2; the sent one is not checked
    assert dq.quality_by_item(world.conn, ["i1"])["i1"]["rules_current"] is True


def test_the_refresh_never_calls_a_model(world, monkeypatch):
    from outreach import personalize
    record_under(world, guide_before_confirmation(), "i1")

    def boom(*a, **k):  # pragma: no cover - would only run on a regression
        raise AssertionError("a model was called")

    monkeypatch.setattr(personalize, "_call_llm", boom)
    dq.refresh_stale(world.conn, CFG, "camp1", apply=True)
