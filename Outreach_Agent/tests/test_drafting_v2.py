"""Phases 2, 3, 4 and 6 -- the v2 drafting pipeline, with the model stubbed (``personalize._call_llm``).

What it proves: the prompt carries the fact sheet and ONLY confirmed CSG claims; the model's structured answer is
assembled with a code-built greeting and exact signature; a draft with errors gets exactly one repair attempt and the
better text is kept; a model failure still gives the template with its reason; styles rotate by construction; v1 is
still available for rollback; and a revision uses the same sheet, never adds an unsupported claim, and explains itself.
Nothing here can reach Gemini: the hermetic conftest guard would fail the test.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from outreach import context, draft_quality as dq, drafting, llm, personalize, positioning
from outreach.config import load_config
from outreach.models import ImportedProspect

SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
POSTINGS = [
    {"title": "Senior Platform Engineer", "location": "Austin, TX", "employment_type": "Full-time", "url_kind": "job",
     "practice_area": "DevSecOps/Platform", "posted_at": "2026-09-01T00:00:00Z",
     "description": "You will run our Kubernetes clusters on AWS. We offer great benefits and a 401(k)."},
    {"title": "Data Engineer", "location": "Remote", "description": "Build pipelines with Spark and Airflow for shipment data."},
]
MIDDLE = (
    "Northwind has a Senior Platform Engineer role open in Austin that has been listed since September, and it centres on "
    "running Kubernetes on AWS. Platform hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about "
    "that role, or is someone else closer to it?")


def prospect(**kw):
    base = dict(research_domain="northwind.io", name="Northwind", industry="Logistics software", region="US",
                description="Northwind builds route-optimization software for freight carriers.",
                contact_name="Dana Lee", contact_email="dana@northwind.io", contact_position="Head of Talent Acquisition",
                hiring_signal="confirmed", open_reqs=POSTINGS, score=91, tier="A",
                raw_prospect={"score": {"explanation": ["Scored 91: heavy hiring"], "tier": "A"}})
    base.update(kw)
    return ImportedProspect(**base)


def answer(subject="Platform hiring at Northwind", body=MIDDLE, **extra):
    return json.dumps({"subject": subject, "body": body, "facts_used": ["R1", "F1"], "csg_claims": ["csg_identity"], **extra})


class Model:
    """A scripted stand-in for ``personalize._call_llm``: records every prompt and replies with the next script item."""

    def __init__(self, monkeypatch, *replies):
        self.prompts: list[str] = []
        self.replies = list(replies)
        monkeypatch.setattr(personalize, "_call_llm", self)

    def __call__(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies[min(len(self.prompts), len(self.replies)) - 1]
        if reply is None:
            llm.record_failure("unavailable")
        return reply


def draft(cfg=None, p=None, **kw):
    return personalize.draft_message(cfg or load_config(), p or prospect(), **kw)


# --- the prompt: the fact sheet in, internal and unconfirmed material out ------------------------------------

def test_the_prompt_carries_the_fact_sheet_and_the_open_roles(monkeypatch):
    m = Model(monkeypatch, answer())
    draft()
    prompt = m.prompts[0]
    assert "F1. What Northwind does: Northwind builds route-optimization software" in prompt
    assert "R1. Senior Platform Engineer (Austin, TX; Full-time; open about " in prompt
    assert "From the job description: You will run our Kubernetes clusters on AWS." in prompt
    assert "R2. Data Engineer (Remote)" in prompt
    assert "401(k)" not in prompt and "great benefits" not in prompt            # job-description boilerplate is stripped


def test_internal_scoring_never_reaches_the_prompt(monkeypatch):
    m = Model(monkeypatch, answer())
    draft(p=prospect(pain_summary="Hiring hard for platform roles."))
    prompt = m.prompts[0]
    assert "Scored 91" not in prompt and "heavy hiring" not in prompt and "91" not in prompt.split("# FACT SHEET")[1].split("# WHAT")[0]
    assert "ANALYST NOTES" in prompt and "do NOT quote" in prompt and "Hiring hard for platform roles." in prompt


def test_only_confirmed_csg_claims_are_shown_to_the_model(monkeypatch):
    m = Model(monkeypatch, answer())
    draft()
    csg = m.prompts[0].split("# WHAT YOU MAY SAY ABOUT CSG")[1].split("# The plan")[0]
    assert "csg_identity: CSG (Career Source Group) is a US talent delivery firm" in csg
    for confirmed in ("csg_identity", "model_direct_hire", "model_contract", "model_contract_to_hire",
                      "delivery_us_onshore", "delivery_latam_nearshore"):
        assert f"{confirmed}:" in csg, confirmed
    for unconfirmed in ("Pakistan", "offshore", "executive search", "embedded", "recruiting-as-a-service", "DevOps roles",
                        "cybersecurity"):
        assert unconfirmed.lower() not in csg.lower(), unconfirmed
    assert "Nothing else about CSG may be stated" in csg


def test_a_newly_confirmed_claim_reaches_the_prompt_and_is_chosen_for_matching_roles(monkeypatch, tmp_path):
    guide = positioning.parse({"claims": [
        {"id": "csg_identity", "kind": "identity", "status": "confirmed", "text": "CSG is a recruiting firm", "source": "x"},
        {"id": "plat", "kind": "practice_area", "status": "confirmed", "text": "CSG recruits DevSecOps and platform engineers",
         "source": "a verifiable source", "use_when": {"practice_areas": ["DevSecOps/Platform"]}},
        {"id": "off", "kind": "delivery", "status": "needs_confirmation", "text": "CSG delivers from Pakistan", "source": "x"}]})
    m = Model(monkeypatch, answer())
    drafting.draft(load_config(), prospect(), guide=guide)
    prompt = m.prompts[0]
    assert "plat: CSG recruits DevSecOps and platform engineers" in prompt and "Pakistan" not in prompt
    assert "relevant confirmed claims are csg_identity, plat" in prompt


def test_with_nothing_confirmed_the_prompt_says_to_add_nothing_about_csg(monkeypatch):
    m = Model(monkeypatch, answer())
    drafting.draft(load_config(), prospect(), guide=positioning.Positioning.empty())
    assert "nothing is confirmed" in m.prompts[0]


def test_the_prompt_forbids_invention_and_names_the_style_plan(monkeypatch):
    m = Model(monkeypatch, answer())
    draft()
    prompt = m.prompts[0]
    for rule in ("Do not invent or estimate", "Do not say or imply the company is NOT hiring", "Do NOT write a greeting",
                 "Plain text only", "Never mention internal terms"):
        assert rule in prompt
    assert "* Opening: " in prompt and "* Closing ask: " in prompt and "{{" not in prompt
    assert "Dana, who owns recruiting" in prompt


def test_the_learning_context_sits_before_the_output_rules(monkeypatch):
    m = Model(monkeypatch, answer())
    draft(learning_context="LEARNED: shorter closing asks reply more often.")
    prompt = m.prompts[0]
    assert "LEARNED: shorter closing asks reply more often." in prompt
    assert prompt.index("LEARNED") < prompt.index("# Output")


def test_an_unknown_hiring_signal_is_stated_as_unknown(monkeypatch):
    m = Model(monkeypatch, answer())
    draft(p=prospect(open_reqs=[], hiring_signal="unknown"))
    assert "does NOT mean they are not hiring" in m.prompts[0]


# --- the structured answer and the assembled email -------------------------------------------------------------

def test_the_greeting_and_signature_are_added_by_code(monkeypatch):
    Model(monkeypatch, answer())
    d = draft()
    assert d.body.startswith("Hi Dana,\n\nNorthwind has a Senior Platform Engineer")
    assert d.body.endswith("\n\nBest,\n" + SIG) and d.body.count(SIG) == 1
    assert d.subject == "Platform hiring at Northwind" and d.personalized_from == "research_data"
    assert d.quality is not None and d.quality.ok and d.facts_used == ["R1", "F1"] and not d.repaired


def test_a_greeting_or_signature_the_model_wrote_anyway_is_not_doubled(monkeypatch):
    Model(monkeypatch, answer(body="Hi Robert,\n\n" + MIDDLE + "\n\nBest regards,\nAffan Jan\nCareer Source Group LLC\n"
                                   "Alpharetta, Georgia\nhttps://careersourcegroup.com/"))
    d = draft()
    assert d.body.count("Hi ") == 1 and d.body.startswith("Hi Dana,") and d.body.count(SIG) == 1
    assert d.body.count("Best") == 1 and "Robert" not in d.body


def test_no_known_first_name_greets_with_there(monkeypatch):
    Model(monkeypatch, answer())
    assert draft(p=prospect(contact_name=None)).body.startswith("Hi there,")


def test_a_code_fenced_json_answer_is_read(monkeypatch):
    Model(monkeypatch, "```json\n" + answer() + "\n```")
    assert draft().subject == "Platform hiring at Northwind"


def test_the_older_subject_body_format_is_still_accepted(monkeypatch):
    Model(monkeypatch, "SUBJECT: Platform hiring at Northwind\n\nBODY: " + f"Hi Dana,\n\n{MIDDLE}\n\nBest,\n{SIG}")
    d = draft()
    assert d.subject == "Platform hiring at Northwind" and d.body.count("Hi Dana,") == 1 and d.quality.ok


def test_personalized_from_keeps_its_meaning(monkeypatch):
    Model(monkeypatch, answer())
    assert draft(p=prospect(pain_summary="x")).personalized_from == "pain_summary"
    Model(monkeypatch, answer())
    assert draft(p=prospect(recommended_angle="y")).personalized_from == "recommended_angle"


# --- failures behave exactly as in Phase 0 ----------------------------------------------------------------------

def test_a_model_failure_is_the_template_with_its_reason(monkeypatch):
    Model(monkeypatch, None)
    d = draft()
    assert d.personalized_from == "template_only" and d.failure.code == "unavailable" and d.quality is None


def test_an_unparseable_answer_is_the_template_with_its_reason(monkeypatch):
    Model(monkeypatch, "I would be happy to help with that!")
    d = draft()
    assert d.personalized_from == "template_only" and d.failure.code == "unparseable"


def test_no_research_means_no_model_call(monkeypatch):
    m = Model(monkeypatch, answer())
    d = draft(p=ImportedProspect(research_domain="x.io", name="X", contact_name="Sam"))
    assert d.personalized_from == "template_only" and d.failure.code == "no_research_data" and m.prompts == []


def test_a_failed_first_call_is_not_repeated_by_the_repair_rule(monkeypatch):
    m = Model(monkeypatch, None)
    draft()
    assert len(m.prompts) == 1


# --- the repair loop ----------------------------------------------------------------------------------------------

BAD = answer(body="We guarantee to place 50 engineers in 14 days.\n\n" + MIDDLE)


def test_a_draft_with_errors_gets_exactly_one_repair_with_the_problems_listed(monkeypatch):
    m = Model(monkeypatch, BAD, answer())
    d = draft()
    assert len(m.prompts) == 2
    assert "# FIX THESE PROBLEMS" in m.prompts[1] and "# FIX THESE PROBLEMS" not in m.prompts[0]
    assert "CSG has not approved" in m.prompts[1] and "not in the company's research" in m.prompts[1]
    assert d.repaired and d.quality.ok and "guarantee" not in d.body


def test_the_repair_is_kept_only_when_it_is_better(monkeypatch):
    worse = answer(body="We guarantee to place 50 engineers in 14 days with nearshore talent.\n\n" + MIDDLE)
    Model(monkeypatch, BAD, worse)
    d = draft()
    assert not d.repaired and "place 50 engineers in 14 days." in d.body and d.quality.errors   # the first draft, with its problems


def test_a_failed_repair_keeps_the_first_draft(monkeypatch):
    Model(monkeypatch, BAD, None)
    d = draft()
    assert not d.repaired and d.personalized_from == "research_data" and d.quality.errors and "50 engineers" in d.body


def test_an_unparseable_repair_keeps_the_first_draft(monkeypatch):
    Model(monkeypatch, BAD, "not json and no labels")
    d = draft()
    assert not d.repaired and d.quality.errors


def test_a_draft_that_still_has_problems_is_returned_with_them_attached(monkeypatch):
    m = Model(monkeypatch, BAD, BAD)
    d = draft()
    assert len(m.prompts) == 3                                  # the first draft + ``repair_attempts`` (2) retries, never more
    assert d.quality.errors and d.personalized_from == "research_data" and d.failure is None


def test_the_number_of_retries_is_configurable_and_bounded(monkeypatch):
    for configured, expected in ((0, 1), (1, 2), (3, 4), (9, 4)):           # a runaway setting is capped at three retries
        cfg = load_config()
        cfg.personalization["quality"] = {"repair_attempts": configured}
        m = Model(monkeypatch, BAD, BAD, BAD, BAD, BAD)
        draft(cfg)
        assert len(m.prompts) == expected, configured


def test_a_clean_draft_costs_one_call(monkeypatch):
    m = Model(monkeypatch, answer())
    draft()
    assert len(m.prompts) == 1


def test_a_warning_that_is_only_a_matter_of_degree_does_not_spend_another_call(monkeypatch):
    asks = answer(body=MIDDLE + " Would you be open to a call? Could we set up a chat? Let me know either way.")
    m = Model(monkeypatch, asks)
    d = draft()
    assert len(m.prompts) == 1 and d.quality.warnings and not d.quality.errors and not d.quality.needs_improvement()


def test_a_stock_opener_earns_a_retry_and_a_better_second_answer_is_kept(monkeypatch):
    stock = answer(body="I'm reaching out about hiring. " + MIDDLE)
    m = Model(monkeypatch, stock, answer())
    d = draft()
    assert len(m.prompts) == 2 and d.repaired is True and not d.quality.needs_improvement()
    assert "reaching out" in m.prompts[1].lower() and "stock" in m.prompts[1].lower() or "template" in m.prompts[1].lower()


def test_a_retry_that_is_not_better_is_never_kept(monkeypatch):
    stock = answer(body="I'm reaching out about hiring. " + MIDDLE)
    worse = answer(body=MIDDLE + " We guarantee a shortlist.")
    m = Model(monkeypatch, stock, worse, worse)
    d = draft()
    assert d.body.startswith("Hi Dana,") and "guarantee" not in d.body and d.quality.has("generic_language")
    assert len(m.prompts) == 3


def test_the_repair_can_be_switched_off(monkeypatch):
    cfg = load_config()
    cfg.personalization["quality"] = {"repair": False}
    m = Model(monkeypatch, BAD, answer())
    d = draft(cfg)
    assert len(m.prompts) == 1 and d.quality.errors


def test_the_unsupported_ids_a_model_cites_are_errors_that_trigger_repair(monkeypatch):
    m = Model(monkeypatch, answer(facts_used=["F1", "F77"]), answer())
    d = draft()
    assert len(m.prompts) == 2 and "not in the company's fact sheet" in m.prompts[1] and d.repaired


# --- styles ---------------------------------------------------------------------------------------------------------

def sheet_of(**kw):
    return context.build(prospect(**kw), now=datetime(2026, 12, 18, tzinfo=timezone.utc))


def test_styles_respect_which_facts_exist():
    no_roles = sheet_of(open_reqs=[])
    assert drafting._eligible(drafting.OPENING_STYLES, no_roles) == ["company_focus"]
    assert "role_observation" not in drafting._eligible(drafting.OPENING_STYLES, no_roles)
    one_role = sheet_of(open_reqs=POSTINGS[:1])
    assert "hiring_picture" not in drafting._eligible(drafting.OPENING_STYLES, one_role)
    assert "hiring_picture" in drafting._eligible(drafting.OPENING_STYLES, sheet_of())
    assert "right_person" not in drafting._eligible(drafting.CTA_STYLES, sheet_of())      # the contact owns recruiting
    assert "right_person" in drafting._eligible(drafting.CTA_STYLES, sheet_of(contact_position="Engineering Manager"))


def test_styles_are_deterministic_and_rotate_across_a_campaign():
    sheet = sheet_of()
    assert drafting.choose_styles(sheet, position=3) == drafting.choose_styles(sheet, position=3)
    openings = [drafting.choose_styles(sheet, position=i)[0] for i in range(8)]
    assert len(set(openings)) == len(drafting._eligible(drafting.OPENING_STYLES, sheet))
    assert all(a != b for a, b in zip(openings, openings[1:]))                 # never the same opening twice running
    asks = {drafting.choose_styles(sheet, position=i)[1] for i in range(8)}
    assert len(asks) >= 2


def test_a_redraft_avoids_the_previous_drafts_styles():
    sheet = sheet_of()
    first = drafting.choose_styles(sheet, position=0)
    again = drafting.choose_styles(sheet, position=0, avoid=first)
    assert again[0] != first[0] and again[1] != first[1]
    only = sheet_of(open_reqs=[])
    assert drafting.choose_styles(only, position=0, avoid=("company_focus", "short_call"))[0] == "company_focus"   # nothing else eligible


def test_the_chosen_styles_are_in_the_prompt_and_on_the_result(monkeypatch):
    m = Model(monkeypatch, answer())
    d = draft()
    opening, ask = d.styles
    assert drafting.OPENING_STYLES[opening][0] in m.prompts[0] and drafting.CTA_STYLES[ask][0] in m.prompts[0]


# --- the campaign's other drafts ----------------------------------------------------------------------------------

def _sib(label, middle, subject="Subject"):
    return dq.Sibling(label, subject, f"Hi Sam,\n\n{middle}\n\nBest,\n{SIG}")


def test_earlier_openings_and_asks_are_listed_so_they_are_not_reused(monkeypatch):
    m = Model(monkeypatch, answer())
    draft(siblings=[_sib("Initech", "Initech lists a Cloud Architect role in Boston. Would a short call help?")])
    assert "Already used in this campaign" in m.prompts[0]
    assert 'opening: "Initech lists a Cloud Architect role in Boston."' in m.prompts[0] and "Would a short call help?" in m.prompts[0]


def test_the_position_in_the_campaign_changes_the_style(monkeypatch):
    m = Model(monkeypatch, answer(), answer())
    first = draft()
    second = draft(siblings=[_sib("Initech", "Initech lists a Cloud Architect role in Boston. Would a short call help?")])
    assert first.styles != second.styles


def test_a_copy_of_another_draft_is_repaired_once_with_a_different_style(monkeypatch):
    copy_of = _sib("Initech", MIDDLE.replace("Northwind", "Initech"))
    fresh = answer(body=("Northwind's Data Engineer opening is remote, with Spark and Airflow pipelines at the centre of it. "
                         "Roles like that are slow to staff when the work needs both.\n\n"
                         "CSG is a US talent delivery firm specialised in technology and AI hiring. If it helps, I can "
                         "send a short outline of how I would approach that search."))
    m = Model(monkeypatch, answer(), fresh)
    d = draft(siblings=[copy_of])
    assert len(m.prompts) == 2 and "wording closely matches another draft" in m.prompts[1]
    assert d.repaired and not d.quality.repetition and "Data Engineer opening" in d.body
    first_styles = drafting.choose_styles(sheet_of(), position=1)
    assert d.styles != first_styles


def test_a_redraft_shows_the_model_what_it_is_replacing(monkeypatch):
    m = Model(monkeypatch, answer())
    draft(previous=("Old subject here", "Hi Dana,\n\nOld opening sentence about nothing.\n\nBest,\nAffan"))
    assert "REDRAFT" in m.prompts[0] and "Old subject here" in m.prompts[0] and "Old opening sentence" in m.prompts[0]


# --- rollback -------------------------------------------------------------------------------------------------------

def test_pipeline_v1_is_still_available_unchanged(monkeypatch):
    cfg = load_config()
    cfg.personalization["pipeline"] = "v1"
    m = Model(monkeypatch, "SUBJECT: Hi there Dana\n\nBODY: A body about Northwind.")
    d = draft(cfg)
    assert "FACT SHEET" not in m.prompts[0] and "Return exactly two fields" in m.prompts[0]
    assert d.body == "A body about Northwind." and d.quality is None and d.personalized_from == "research_data"


def test_v2_is_the_default():
    assert personalize._pipeline(load_config()) == "v2"
    cfg = load_config()
    cfg.personalization.pop("pipeline", None)
    assert personalize._pipeline(cfg) == "v2"


def test_signature_text_comes_from_the_config(monkeypatch):
    cfg = load_config()
    cfg.personalization["sender_signature"] = "Pat Doe\nExample LLC"
    Model(monkeypatch, answer())
    assert draft(cfg).body.endswith("Best,\nPat Doe\nExample LLC")


# --- revision (Phase 6) -----------------------------------------------------------------------------------------------

CURRENT = f"Hi Dana,\n\n{MIDDLE}\n\nBest,\n{SIG}"


def revise(m_replies, instruction="make it a little shorter", monkeypatch=None, p=None, **kw):
    m = Model(monkeypatch, *m_replies)
    try:
        out = personalize.revise_message(load_config(), p or prospect(), current_subject="Platform hiring at Northwind",
                                         current_body=CURRENT, instruction=instruction, **kw)
    finally:
        pass
    return m, out


def rev_answer(body=CURRENT, subject="Platform hiring at Northwind", note="", **extra):
    return json.dumps({"subject": subject, "body": body, "note": note, **extra})


def test_a_revision_uses_the_fact_sheet_the_confirmed_claims_and_the_known_issues(monkeypatch):
    stale = CURRENT.replace("Platform hires like that tend to take longer than a team expects.", "I hope this finds you well.")
    m = Model(monkeypatch, rev_answer(body=stale))
    personalize.revise_message(load_config(), prospect(), current_subject="Platform hiring at Northwind",
                               current_body=stale, instruction="make it warmer")
    prompt = m.prompts[0]
    assert "R1. Senior Platform Engineer" in prompt and "csg_identity: CSG (Career Source Group)" in prompt
    assert "pakistan" not in prompt.lower() and "executive search" not in prompt.lower() and "make it warmer" in prompt
    assert "delivery_latam_nearshore:" in prompt and "model_direct_hire:" in prompt   # the confirmed capabilities reach a revision
    assert "Stock phrases make the email read like a template" in prompt           # the existing draft's own issue
    assert "Make ONLY the change" in prompt or "smallest edit" in prompt


def test_a_supported_revision_is_applied_and_the_signature_stays_exact(monkeypatch):
    shorter = f"Hi Dana,\n\nNorthwind has a Senior Platform Engineer role open in Austin running Kubernetes on AWS. CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about it?\n\nBest,\n{SIG}"
    m, out = revise([rev_answer(body=shorter)], monkeypatch=monkeypatch)
    assert out.applied and out.body == shorter and out.personalized_from == "revision" and out.body.count(SIG) == 1


def test_a_revision_that_lost_the_signature_gets_it_back_once(monkeypatch):
    m, out = revise([rev_answer(body=f"Hi Dana,\n\n{MIDDLE}\n\nBest,\nAffan")], monkeypatch=monkeypatch)
    assert out.body.count(SIG) == 1 and out.body.rstrip().endswith("https://careersourcegroup.com/")


def test_the_model_can_explain_what_it_could_not_do(monkeypatch):
    m, out = revise([rev_answer(note="CSG's AI hiring experience is not an approved claim, so I left it out.")],
                    instruction="mention our AI hiring experience", monkeypatch=monkeypatch)
    assert out.applied and "not an approved claim" in out.note and out.body == CURRENT


def test_a_revision_that_adds_an_unsupported_claim_is_retried_once(monkeypatch):
    invented = CURRENT.replace("Platform hires like", "We have placed 40 platform engineers; hires like")
    m, out = revise([rev_answer(body=invented), rev_answer(body=CURRENT, note="Left out the placement claim.")],
                    instruction="mention how many engineers we placed", monkeypatch=monkeypatch)
    assert len(m.prompts) == 2 and "# FIX THESE PROBLEMS" in m.prompts[1]
    assert out.applied and "40" not in out.body and out.note.startswith("Left out")


def test_a_revision_that_still_adds_an_unsupported_claim_is_not_applied(monkeypatch):
    invented = CURRENT.replace("Platform hires like", "We have placed 40 platform engineers; hires like")
    m, out = revise([rev_answer(body=invented), rev_answer(body=invented)], instruction="say we placed 40 engineers",
                    monkeypatch=monkeypatch)
    assert len(m.prompts) == 2                                                   # one repair, never more
    assert out.applied is False and out.body == CURRENT and out.subject == "Platform hiring at Northwind"
    assert "not applied" in out.note and "approved CSG positioning" in out.note


def test_an_issue_the_draft_already_had_is_not_blamed_on_the_revision(monkeypatch):
    already_bad = CURRENT.replace("Platform hires like", "We guarantee results; hires like")
    m = Model(monkeypatch, rev_answer(body=already_bad))
    out = personalize.revise_message(load_config(), prospect(), current_subject="Platform hiring at Northwind",
                                     current_body=already_bad, instruction="change the subject")
    assert len(m.prompts) == 1 and out.applied                                    # nothing NEW was introduced


# --- audit finding D: a revision is judged on the claims it contains, not on issue categories -------------------

HAD_ONE = CURRENT.replace("Platform hires like", "We guarantee results; hires like")        # banned_claim: "guarantee"
HAD_BOTH = HAD_ONE.replace("take longer than a team expects.", "take longer than a team expects, and we've helped many.")


def revise_body(monkeypatch, current, replies, instruction="tighten the wording", p=None):
    m = Model(monkeypatch, *replies)
    out = personalize.revise_message(load_config(), p or prospect(), current_subject="Platform hiring at Northwind",
                                     current_body=current, instruction=instruction)
    return m, out


def banned(body):
    return sorted(i.detail.split(" -- ")[0].strip('"').lower() for i in dq.evaluate(
        load_config(), prospect(), "Platform hiring at Northwind", body,
        sheet=context.build(prospect()), guide=positioning.load()).errors if i.code == "banned_claim")


def test_a_second_unsupported_claim_of_the_same_category_is_not_applied(monkeypatch):
    adds_another = HAD_ONE.replace("take longer than a team expects.", "take longer than a team expects, and we've helped many.")
    assert banned(HAD_ONE) == ["guarantee"] and len(banned(adds_another)) == 2          # same category, a second claim
    m, out = revise_body(monkeypatch, HAD_ONE, [rev_answer(body=adds_another), rev_answer(body=adds_another)])
    assert len(m.prompts) == 2                                                         # the one repair, never more
    assert "we've helped" in m.prompts[1].lower()                                      # the repair names the NEW claim only
    assert "guarantee" not in m.prompts[1].split("# FIX THESE PROBLEMS")[1].lower()
    assert out.applied is False and "not applied" in out.note and "we've helped" in out.note.lower()


def test_a_rejected_revision_leaves_the_original_subject_and_body_unchanged(monkeypatch):
    adds_another = HAD_ONE.replace("take longer than a team expects.", "take longer than a team expects, and we've helped many.")
    m, out = revise_body(monkeypatch, HAD_ONE, [rev_answer(body=adds_another, subject="A brand new subject line"),
                                                rev_answer(body=adds_another, subject="A brand new subject line")])
    assert out.applied is False
    assert out.body == HAD_ONE and out.subject == "Platform hiring at Northwind"
    assert "we've helped" not in out.body.lower() and "brand new" not in out.subject
    assert out.personalized_from == "revision" and out.quality is not None


def test_a_second_different_number_is_a_new_claim_but_the_same_number_is_not(monkeypatch):
    had_number = CURRENT.replace("Platform hires like", "Teams of 40 engineers like")
    adds_number = had_number.replace("Teams of 40 engineers", "Teams of 40 engineers and 60 analysts")
    m, out = revise_body(monkeypatch, had_number, [rev_answer(body=adds_number), rev_answer(body=adds_number)])
    assert out.applied is False and out.body == had_number and "60" in out.note and "40 engineers" not in out.note
    same = had_number.replace("longer than a team expects", "much longer than a team expects")
    m, out = revise_body(monkeypatch, had_number, [rev_answer(body=same)])
    assert len(m.prompts) == 1 and out.applied and out.body == same                    # 40 was already there


def test_existing_unsupported_claims_may_stay_when_nothing_new_is_added(monkeypatch):
    reworded = HAD_BOTH.replace("take longer than", "usually take longer than")
    m, out = revise_body(monkeypatch, HAD_BOTH, [rev_answer(body=reworded)])
    assert len(m.prompts) == 1 and out.applied and out.body == reworded               # both old claims kept: not blamed
    dropped = HAD_BOTH.replace(", and we've helped many", "")
    m, out = revise_body(monkeypatch, HAD_BOTH, [rev_answer(body=dropped)])
    assert out.applied and out.body == dropped                                         # fewer claims is always fine


def test_a_supported_addition_is_not_rejected_even_when_the_draft_has_old_errors(monkeypatch):
    p = prospect(description="Northwind builds route-optimization software for freight carriers. It has 250 engineers.")
    adds_supported = HAD_ONE.replace("hires like that", "hires on a team of 250 engineers tend to")
    assert adds_supported != HAD_ONE
    m, out = revise_body(monkeypatch, HAD_ONE, [rev_answer(body=adds_supported)], p=p)
    assert len(m.prompts) == 1 and out.applied and "250 engineers" in out.body
    assert out.note == ""


def test_a_retry_that_removes_the_new_claim_is_applied(monkeypatch):
    adds_another = HAD_ONE.replace("take longer than a team expects.", "take longer than a team expects, and we've helped many.")
    fixed = HAD_ONE.replace("take longer than a team expects.", "take longer than most teams expect.")
    m, out = revise_body(monkeypatch, HAD_ONE, [rev_answer(body=adds_another), rev_answer(body=fixed, note="Dropped it.")])
    assert len(m.prompts) == 2 and out.applied and out.body == fixed and "we've helped" not in out.body.lower()


def test_claim_key_separates_claims_inside_one_category():
    key = drafting.claim_key
    a, b = dq.Issue("banned_claim", dq.ERROR, '"guarantee" -- r'), dq.Issue("banned_claim", dq.ERROR, '"we\'ve  helped" -- r')
    assert key(a) != key(b) and key(b) == key(dq.Issue("banned_claim", dq.ERROR, '"WE\'VE HELPED" -- r'))
    assert key(dq.Issue("unsupported_number", dq.ERROR, "$200,000")) == key(dq.Issue("unsupported_number", dq.ERROR, "200,000"))
    assert key(dq.Issue("unsupported_number", dq.ERROR, "40")) != key(dq.Issue("unsupported_number", dq.ERROR, "60"))
    assert key(dq.Issue("too_long", dq.ERROR, "130 words")) == key(dq.Issue("too_long", dq.ERROR, "150 words"))  # not a claim


def test_a_revision_failure_still_raises_with_the_reason(monkeypatch):
    Model(monkeypatch, None)
    with pytest.raises(RuntimeError, match="could not revise this message"):
        personalize.revise_message(load_config(), prospect(), current_subject="S", current_body=CURRENT, instruction="x")
    Model(monkeypatch, "no structure at all")
    with pytest.raises(RuntimeError, match="could not be parsed"):
        personalize.revise_message(load_config(), prospect(), current_subject="S", current_body=CURRENT, instruction="x")


def test_a_revision_in_the_older_format_is_still_read(monkeypatch):
    m, out = revise([f"SUBJECT: Platform hiring at Northwind\n\nBODY: {CURRENT}"], monkeypatch=monkeypatch)
    assert out.applied and out.body == CURRENT


def test_revise_v1_is_unchanged_for_rollback(monkeypatch):
    cfg = load_config()
    cfg.personalization["pipeline"] = "v1"
    m = Model(monkeypatch, "SUBJECT: S\n\nBODY: B")
    out = personalize.revise_message(cfg, prospect(), current_subject="S0", current_body="B0", instruction="shorter")
    assert "FACT SHEET" not in m.prompts[0] and out.body == "B" and out.applied
