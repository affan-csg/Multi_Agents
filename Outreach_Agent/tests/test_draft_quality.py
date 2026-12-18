"""Phases 1 and 5 -- the automatic draft quality check and the campaign repetition check.

Deterministic and offline: ``draft_quality.evaluate`` never calls a model. Every check has a table-driven case that
fires it AND one that must not (a legitimate similarity or an ordinary sentence is not flagged).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from outreach import context, draft_quality as dq, positioning
from outreach.config import load_config
from outreach.models import ImportedProspect

CFG = load_config()
SIG = "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
GUIDE = positioning.load()                                   # the packaged guide: identity + five confirmed capabilities

POSTINGS = [
    {"title": "Senior Platform Engineer", "location": "Austin, TX", "employment_type": "Full-time", "url_kind": "job",
     "practice_area": "DevSecOps/Platform", "posted_at": "2026-09-01T00:00:00Z",
     "description": "You will run our Kubernetes clusters on AWS and improve deployment reliability."},
    {"title": "Data Engineer", "location": "Remote", "description": "Build pipelines with Spark and Airflow for shipment data."},
]


def prospect(**kw):
    base = dict(research_domain="northwind.io", name="Northwind", industry="Logistics software", region="US",
                description="Northwind builds route-optimization software for freight carriers.",
                contact_name="Dana Lee", contact_email="dana@northwind.io", contact_position="Head of Talent Acquisition",
                hiring_signal="confirmed", open_reqs=POSTINGS)
    base.update(kw)
    return ImportedProspect(**base)


def email(middle, greeting="Hi Dana,", sig=SIG):
    return f"{greeting}\n\n{middle}\n\nBest,\n{sig}"


GOOD_MIDDLE = (
    "Northwind has a Senior Platform Engineer role open in Austin that has been listed since September, and it centres on "
    "running Kubernetes on AWS. Platform hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about "
    "that role, or is someone else closer to it?")
GOOD_SUBJECT = "Platform hiring at Northwind"


def check(subject=GOOD_SUBJECT, body=None, *, p=None, siblings=(), **kw):
    p = p or prospect()
    return dq.evaluate(CFG, p, subject, email(GOOD_MIDDLE) if body is None else body, sheet=context.build(p, now=NOW),
                       guide=GUIDE, siblings=siblings, **kw)


def codes(report):
    return {i.code for i in report.issues}


# --- the baseline -------------------------------------------------------------------------------------------

def test_a_well_formed_supported_draft_has_no_issues():
    report = check()
    assert report.ok and report.issues == [] and report.score == 0 and not report.needs_repair()
    assert report.as_dict()["ok"] is True


def test_every_issue_has_a_message_a_category_and_a_severity():
    for code in dq.MESSAGES:
        assert code in dq.CATEGORY, code
    issue = dq.Issue("unsupported_number", dq.ERROR, "50")
    assert issue.as_dict() == {"code": "unsupported_number", "severity": "error", "category": "claims",
                               "message": dq.MESSAGES["unsupported_number"], "detail": "50"}


# --- format -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("subject, code, severity", [
    ("", "missing_subject", dq.ERROR),
    ("Hi", "missing_subject", dq.ERROR),
    ("A subject\nwith a second line", "subject_multiline", dq.ERROR),
    ("**SUBJECT:** Platform hiring at Northwind", "markdown", dq.ERROR),
    ("`Platform` hiring at Northwind", "markdown", dq.ERROR),
    ("Platform hiring at Northwind and the engineers you are looking for this quarter", "subject_too_long", dq.WARNING),
])
def test_subject_checks(subject, code, severity):
    report = check(subject=subject)
    assert any(i.code == code and i.severity == severity for i in report.issues), report.codes()


def test_leftover_labels_and_placeholders_are_errors():
    assert "leftover_label" in codes(check(body="SUBJECT: x\n\n" + email(GOOD_MIDDLE)))
    assert "leftover_label" in codes(check(body=email("**BODY:** " + GOOD_MIDDLE)))
    for text in ("{{company_name}}", "[Company Name]", "<first_name>", "TODO", "lorem ipsum"):
        assert "placeholder" in codes(check(body=email(GOOD_MIDDLE + " " + text))), text
    assert "placeholder" not in codes(check())


@pytest.mark.parametrize("middle", [
    "**Northwind** has a Senior Platform Engineer role open in Austin running Kubernetes on AWS. " + GOOD_MIDDLE,
    "## Hello\n" + GOOD_MIDDLE,
    "```\n" + GOOD_MIDDLE + "\n```",
    "See [our site](https://careersourcegroup.com) for details. " + GOOD_MIDDLE,
])
def test_markdown_in_the_body_is_an_error(middle):
    assert "markdown" in codes(check(body=email(middle)))


def test_a_bulleted_list_is_only_a_warning():
    report = check(body=email(GOOD_MIDDLE + "\n- first thing\n- second thing"))
    assert any(i.code == "list_formatting" and i.severity == dq.WARNING for i in report.issues)
    assert "markdown" not in codes(report)


def test_body_length_checks():
    assert "missing_body" in codes(check(body=email("Hello there.")))
    short = check(body=email("Northwind lists a Senior Platform Engineer role in Austin. Open to a short call?"))
    assert "too_short" in codes(short) and "missing_body" not in codes(short)
    long_middle = GOOD_MIDDLE + " " + "Northwind lists a platform engineer role in Austin and a data engineer role. " * 8
    assert any(i.code == "too_long" for i in check(body=email(long_middle)).issues)


def test_the_signature_must_appear_exactly_once_and_last():
    assert "signature_missing" in codes(check(body=f"Hi Dana,\n\n{GOOD_MIDDLE}\n\nBest,\nAffan"))
    assert "signature_repeated" in codes(check(body=email(GOOD_MIDDLE) + "\n\n" + SIG))
    assert "signature_not_last" in codes(check(body=email(GOOD_MIDDLE) + "\n\nP.S. Happy to chat any time."))
    assert not codes(check()) & {"signature_missing", "signature_repeated", "signature_not_last"}


def test_the_greeting_must_name_the_contact():
    assert "greeting_mismatch" in codes(check(body=email(GOOD_MIDDLE, greeting="Hi Robert,")))
    assert "greeting_missing" in codes(check(body=f"{GOOD_MIDDLE}\n\nBest,\n{SIG}"))
    assert not codes(check(body=email(GOOD_MIDDLE, greeting="Hello Dana,"))) & {"greeting_mismatch", "greeting_missing"}
    assert not codes(check(body=email(GOOD_MIDDLE, greeting="Hi there,"))) & {"greeting_mismatch"}


# --- personalization ----------------------------------------------------------------------------------------

def test_the_generic_template_is_an_error():
    from outreach import personalize
    p = prospect()
    template = personalize._fallback_template(p, SIG)
    report = dq.evaluate(CFG, p, template.subject, template.body, sheet=context.build(p, now=NOW), guide=GUIDE)
    assert "generic_template" in codes(report)


def test_a_message_that_could_be_about_any_company_is_weakly_personalized():
    generic = ("We help growing companies fill technical roles through a flexible hiring approach built around what "
               "your team actually needs. CSG is a US talent delivery firm specialised in technology and AI hiring. "
               "Would a short conversation about your hiring plans be useful for you this quarter?")
    report = check(body=email(generic))
    assert "weak_personalization" in codes(report) and "missing_context" in codes(report)


def test_naming_a_real_role_counts_as_context():
    assert "missing_context" not in codes(check())


def test_a_template_draft_is_judged_on_format_only():
    from outreach import personalize
    p = prospect()
    template = personalize._fallback_template(p, SIG)
    report = dq.evaluate(CFG, p, template.subject, template.body, sheet=context.build(p, now=NOW), guide=GUIDE,
                         is_template=True)
    assert not codes(report) & {"generic_template", "weak_personalization", "missing_context", "unsupported_number"}


# --- unsupported claims -------------------------------------------------------------------------------------

@pytest.mark.parametrize("sentence, code, detail", [
    ("We have helped place 50 engineers.", "unsupported_number", "50"),
    ("It could cut your agency spend by 30%.", "unsupported_number", "30%"),
    ("Founded in 2012, we know this market.", "unsupported_number", "2012"),
    ("A budget of $200,000 is typical.", "unsupported_number", "$200,000"),
    ("Your Rust and Terraform stack stands out.", "unsupported_technology", "Rust"),
    ("The Quantum Engineer opening looks interesting.", "unsupported_role", "Quantum Engineer"),
    ("Northwind is not currently hiring engineers.", "unsupported_hiring_claim", ""),
    ("There are no open roles right now.", "unsupported_hiring_claim", ""),
    ("We guarantee a shortlist.", "banned_claim", "guarantee"),
    ("We've helped dozens of logistics firms.", "banned_claim", "We've helped"),
    ("We offer offshore teams in Pakistan.", "unconfirmed_service", "CSG delivers talent from Pakistan"),
    ("We also run executive search for CTOs.", "unconfirmed_service", "CSG runs executive search"),
    ("Our research gave Northwind a Tier A score.", "internal_jargon", "Tier A"),
])
def test_unsupported_claims_are_errors(sentence, code, detail):
    report = check(body=email(GOOD_MIDDLE + " " + sentence))
    hits = [i for i in report.issues if i.code == code]
    assert hits, report.codes()
    assert hits[0].severity in (dq.ERROR, dq.WARNING)
    if detail:
        assert any(detail.lower() in i.detail.lower() for i in hits)


def test_unsupported_claims_that_are_errors_trigger_repair():
    assert check(body=email(GOOD_MIDDLE + " We guarantee a shortlist.")).needs_repair()


@pytest.mark.parametrize("sentence", [
    "Would a 15-minute call next week work?",
    "I can send a 20 minute outline.",
    "It looks like a 1:1 conversation would help.",
    "Northwind lists a Senior Platform Engineer in Austin, TX.",
    "The role centres on Kubernetes and AWS.",
    "Hiring for a platform team often runs ahead of recruiting capacity.",
])
def test_supported_or_harmless_sentences_are_not_flagged(sentence):
    report = check(body=email(GOOD_MIDDLE + " " + sentence))
    assert not codes(report) & {"unsupported_number", "unsupported_technology", "unsupported_role", "banned_claim",
                                "unsupported_hiring_claim", "unconfirmed_service", "internal_jargon"}, report.codes()


def test_a_number_the_research_states_is_supported():
    p = prospect(open_reqs=POSTINGS + [{"title": "Support Engineer", "description": "Join a team of 40 engineers."}],
                 raw_prospect={"company": {"research_outcomes": {"_job_intelligence": {"open_roles": 7}}}})
    report = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " Northwind lists 7 open roles."),
                         sheet=context.build(p, now=NOW), guide=GUIDE)
    assert "unsupported_number" not in codes(report)
    unsupported = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " Northwind lists 9 open roles."),
                              sheet=context.build(p, now=NOW), guide=GUIDE)
    assert "unsupported_number" in codes(unsupported)


# --- audit finding A: a role's age is evidence; numbers match exactly -------------------------------------------

def _judge(sentence, p=None):
    p = p or prospect()
    return dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " " + sentence), sheet=context.build(p, now=NOW), guide=GUIDE)


def _unsupported(report):
    return sorted(i.detail for i in report.issues if i.code == "unsupported_number")


def test_the_role_age_the_sheet_shows_is_evidence_for_that_number():
    sheet = context.build(prospect(), now=NOW)
    assert sheet.roles[0].age_days == 108 and "open about 108 days" in sheet.render()
    assert "open about 108 days" in sheet.support_text()                      # rendered and checked from one phrase
    assert _unsupported(_judge("The Senior Platform Engineer role has been open about 108 days.")) == []
    assert _unsupported(_judge("That role has now been open for 108 days.")) == []


def test_only_the_age_the_sheet_states_is_supported():
    assert _unsupported(_judge("The Senior Platform Engineer role has been open about 109 days.")) == ["109"]
    assert _unsupported(_judge("The role has been open 90 days.")) == ["90"]
    assert _unsupported(_judge("The Data Engineer role has been open 108 days.")) == []   # the number is the sheet's own
    no_age = prospect(open_reqs=[{"title": "Data Engineer", "location": "Remote"}])          # no date: no age on the sheet
    assert "days" not in context.build(no_age, now=NOW).support_text()
    assert _unsupported(_judge("It has been open 108 days.", p=no_age)) == ["108"]


def test_numbers_match_exactly_never_by_substring():
    p = prospect(description="Northwind builds route-optimization software. It has 500 employees and raised $5,000,000.")
    assert _unsupported(_judge("Northwind has 500 employees.", p)) == []
    assert _unsupported(_judge("Northwind has 50 employees.", p)) == ["50"]                  # 50 is not inside 500
    assert _unsupported(_judge("Northwind has 5 employees.", p)) == []                       # a lone digit counts nothing
    assert _unsupported(_judge("Northwind has 5,000 employees.", p)) == ["5,000"]            # 5,000 is not 5,000,000
    assert _unsupported(_judge("Northwind has 5000 employees and 5,000,000 in funding.", p)) == ["5000"]


@pytest.mark.parametrize("sheet_text, sentence, unsupported", [
    ("It has 1,200 employees.", "It has 1200 employees.", []),
    ("It raised $50 million.", "It raised $50M.", []),
    ("It raised $50M.", "It raised 50 million.", []),
    ("It raised 50,000,000.", "It raised $50M.", []),
    ("Revenue grew 30%.", "Revenue grew 30 percent.", []),
    ("Revenue grew 30%.", "Revenue grew 30.", ["30"]),            # a plain 30 is not 30%
    ("It has 50 employees.", "It has 50%.", ["50%"]),             # nor is 50% a headcount of 50
    ("It has 50 employees.", "It has 500 employees.", ["500"]),
    ("It has 50 employees.", "It has 50k employees.", ["50k"]),
    ("Founded in 2019.", "Founded in 2019.", []),
    ("Founded in 2019.", "Founded in 2012.", ["2012"]),
    ("Founded in 2019.", "Founded in 20190.", ["20190"]),
])
def test_equal_quantities_match_and_nothing_else_does(sheet_text, sentence, unsupported):
    p = prospect(description=f"Northwind builds route-optimization software. {sheet_text}")
    assert _unsupported(_judge(sentence, p)) == unsupported


def test_norm_number_states_the_quantity():
    n = dq.norm_number
    assert n("$50M") == n("50 million") == n("50,000,000") == n("US$50m") == "50000000"
    assert n("1,200") == n("1200") == n("1200.0") == "1200"
    assert n("30%") == n("30 percent") == "30%" and n("30") == "30" != n("30%")
    assert n("50") != n("500") != n("5000")
    assert n("2.5x") == "2.5x" and n("$1.50") == n("1.5")


def test_a_technology_the_roles_name_is_supported_and_the_analyst_notes_do_not_count():
    p = prospect(pain_summary="Scaling quickly with Rust and Go.")
    sheet = context.build(p, now=NOW)
    assert "unsupported_technology" not in codes(dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE), sheet=sheet, guide=GUIDE))
    bad = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " Your Rust work is notable."), sheet=sheet, guide=GUIDE)
    assert "unsupported_technology" in codes(bad)


def test_not_hiring_wording_is_allowed_only_when_research_confirms_there_are_no_roles():
    p = prospect(open_reqs=[], hiring_signal="confirmed")
    sentence = " There are no open roles at the moment."
    ok = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + sentence), sheet=context.build(p, now=NOW), guide=GUIDE)
    assert "unsupported_hiring_claim" not in codes(ok)
    unknown = prospect(open_reqs=[], hiring_signal="unknown")
    bad = dq.evaluate(CFG, unknown, GOOD_SUBJECT, email(GOOD_MIDDLE + sentence), sheet=context.build(unknown, now=NOW), guide=GUIDE)
    assert "unsupported_hiring_claim" in codes(bad)


def test_a_service_a_company_itself_names_is_not_an_unconfirmed_csg_service():
    p = prospect(open_reqs=[{"title": "DevOps Engineer", "description": "Run CI/CD."}])
    report = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " Your DevOps Engineer opening is the kind we follow."),
                         sheet=context.build(p, now=NOW), guide=GUIDE)
    assert "unconfirmed_service" not in codes(report)


def test_a_confirmed_service_may_be_mentioned():
    guide = positioning.parse({"claims": [
        {"id": "ident", "kind": "identity", "status": "confirmed", "text": "CSG is a recruiting firm", "source": "x"},
        {"id": "nearshore", "kind": "delivery", "status": "confirmed", "text": "CSG delivers nearshore talent",
         "source": "a verifiable source", "mentions": ["nearshore"]}], "never_claim": []})
    p = prospect()
    report = dq.evaluate(CFG, p, GOOD_SUBJECT, email(GOOD_MIDDLE + " We also have nearshore talent."),
                         sheet=context.build(p, now=NOW), guide=guide)
    assert "unconfirmed_service" not in codes(report)


def test_cited_ids_must_exist_and_be_confirmed():
    assert "unknown_fact_id" in codes(check(facts_used=["F1", "F99"]))
    assert "unknown_fact_id" not in codes(check(facts_used=["F1", "R1"]))
    assert "unconfirmed_claim_id" in codes(check(csg_claims=["csg_identity", "practice_devops"]))
    assert "unconfirmed_claim_id" not in codes(check(csg_claims=["csg_identity"]))


# --- language and in-email repetition -----------------------------------------------------------------------

def test_stock_phrases_are_a_warning():
    report = check(body=email("I hope this finds you well. " + GOOD_MIDDLE + " We have top talent and world-class service."))
    hit = [i for i in report.issues if i.code == "generic_language"]
    assert hit and hit[0].severity == dq.WARNING and "hope this finds you well" in hit[0].detail
    assert not check().has("generic_language")


def test_a_repeated_sentence_and_a_second_ask_are_warnings():
    twice = GOOD_MIDDLE + " Platform hires like that tend to take longer than a team expects."
    assert check(body=email(twice)).has("internal_repetition")
    asks = GOOD_MIDDLE + " Would you be open to a call? Could we set up a chat? Let me know either way."
    assert check(body=email(asks)).has("multiple_asks")
    assert not check().has("multiple_asks") and not check().has("internal_repetition")


# --- repetition across a campaign (Phase 5) ------------------------------------------------------------------

OTHER_MIDDLE = (
    "Acme lists a Data Engineer role in Denver that has been open since June, and it centres on Snowflake and dbt. "
    "Analytics hires like that tend to take longer than a team expects.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. Are you the right person to talk to about "
    "that role, or is someone else closer to it?")


def sibling(label, middle, subject="Data hiring at Acme", sig=SIG):
    return dq.Sibling(label=label, subject=subject, body=email(middle, greeting="Hi Sam,", sig=sig))


def test_copying_another_drafts_wording_is_reported_with_the_company_it_matches():
    twin = dq.Sibling(label="Initech", subject="Something else entirely",
                      body=email(GOOD_MIDDLE.replace("Northwind", "Initech"), greeting="Hi Peter,"))
    report = check(siblings=[twin])
    assert {"repetitive_body", "repetitive_opening"} <= codes(report) and report.needs_repair()
    assert report.similar_to and report.similar_to[0]["company"] == "Initech"
    assert any("Initech" in i.detail for i in report.issues if i.code == "repetitive_body")
    assert all(i.severity == dq.WARNING for i in report.repetition)


LEGIT_MIDDLE = (
    "Acme's two analytics openings, a Data Engineer in Denver and a BI Developer, point to a team still building out its "
    "reporting layer. Snowflake and dbt work tends to be slow to staff when the market is this competitive.\n\n"
    "CSG is a US talent delivery firm specialised in technology and AI hiring. If it would be useful, I can outline how "
    "I would approach those searches.")


def test_legitimate_similarity_is_not_repetition():
    """Same signature, greeting, sign-off and the confirmed CSG description, a different company, roles and wording: not a copy."""
    report = check(siblings=[sibling("Acme", LEGIT_MIDDLE)])
    assert report.repetition == [] and report.similar_to == []


def test_a_near_copy_of_the_template_shape_is_repetition_even_for_another_company():
    report = check(siblings=[sibling("Acme", OTHER_MIDDLE)])
    assert report.has("repetitive_body") and report.similar_to[0]["company"] == "Acme"


def test_the_confirmed_csg_sentence_alone_never_counts():
    only_identity = ("CSG is a US talent delivery firm specialised in technology and AI hiring. "
                     "Lumen lists a Staff Security Engineer role and a GRC Analyst role open since March.")
    report = check(siblings=[sibling("Lumen", only_identity)])
    assert not report.has("repetitive_body")


def test_one_shared_closing_question_is_fine_but_a_pattern_is_not():
    ask = "Are you the right person to talk to about that role, or is someone else closer to it?"
    other = ("Globex lists a Cloud Architect role in Boston and a Security Analyst role, both open for months, "
             "centred on Azure migrations. " + ask)
    assert not check(siblings=[sibling("Globex", other)]).has("repetitive_cta")
    many = [sibling(f"Co{i}", other.replace("Globex", f"Co{i}"), subject=f"Subject number {i} here") for i in range(3)]
    assert check(siblings=many).has("repetitive_cta")


def test_subjects_repeat_only_after_two_other_drafts_share_them():
    sibs = [sibling(f"Co{i}", OTHER_MIDDLE, subject=f"Platform hiring at Co{i}") for i in range(2)]
    assert check(siblings=sibs[:1]).has("repetitive_subject") is False      # one other draft: a coincidence
    assert check(siblings=sibs).has("repetitive_subject")
    unrelated = [sibling("Co", OTHER_MIDDLE, subject="Your Kubernetes roles")] * 2
    assert not check(siblings=unrelated).has("repetitive_subject")


def test_repetition_thresholds_come_from_the_config():
    twin = dq.Sibling("Initech", "Other subject", email(GOOD_MIDDLE.replace("Northwind", "Initech"), greeting="Hi Peter,"))
    assert check(siblings=[twin]).has("repetitive_body")
    cfg = load_config()
    cfg.personalization["quality"] = {"body_overlap": 1.1, "opening_similarity": 1.1}
    p = prospect()
    loose = dq.evaluate(cfg, p, GOOD_SUBJECT, email(GOOD_MIDDLE), sheet=context.build(p, now=NOW), guide=GUIDE,
                        siblings=[twin])
    assert not loose.has("repetitive_body")


def test_an_empty_campaign_or_template_siblings_cannot_repeat():
    assert check(siblings=[]).repetition == []


def test_names_are_masked_so_two_companies_with_the_same_template_are_still_caught():
    body_a = email("Hiring a platform engineer takes longer than most teams plan for, and general job boards rarely help "
                   "for roles this specialised, so outside help is usually worth a look. Would you be open to a short "
                   "conversation this month about how Northwind is approaching it?")
    body_b = email("Hiring a platform engineer takes longer than most teams plan for, and general job boards rarely help "
                   "for roles this specialised, so outside help is usually worth a look. Would you be open to a short "
                   "conversation this month about how Initech is approaching it?", greeting="Hi Peter,")
    report = check(body=body_a, siblings=[dq.Sibling("Initech", "A different subject line", body_b)])
    assert report.has("repetitive_body")


# --- reading and keeping the result --------------------------------------------------------------------------

def test_settings_use_defaults_and_accept_overrides():
    assert dq.settings(None)["max_body_words"] == 150
    cfg = load_config()
    cfg.personalization["quality"] = {"max_body_words": 90, "ngram": "bogus", "nonsense": 1}
    out = dq.settings(cfg)
    assert out["max_body_words"] == 90 and out["ngram"] == 5 and "nonsense" not in out


def test_the_report_orders_what_a_repair_must_beat():
    clean = dq.QualityReport([])
    warn = dq.QualityReport([dq.Issue("generic_language", dq.WARNING)])
    rep = dq.QualityReport([dq.Issue("repetitive_body", dq.WARNING)])
    err = dq.QualityReport([dq.Issue("banned_claim", dq.ERROR)])
    assert clean.score < warn.score < rep.score < err.score
    assert err.feedback() and rep.feedback() and not warn.feedback()


def test_evaluate_never_raises_on_odd_text():
    for subject, body in ((None, None), ("", ""), ("x" * 5000, "y" * 50000), ("\x00", "퟿ Hi,\n\n\n")):
        dq.evaluate(CFG, None, subject, body)
        dq.evaluate(CFG, prospect(), subject, body, sheet=context.build(prospect(), now=NOW))
