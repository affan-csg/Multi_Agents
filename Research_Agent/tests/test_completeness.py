"""Research completeness and accuracy: company-specific searching, the one
planned follow-up, recent changes, ownership, funding and office holders.
Offline; every name is made up."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import test_research_phase2 as t2  # noqa: E402

from csg import coverage, dossier, recency, recovery  # noqa: E402
from csg.discovery import research  # noqa: E402
from csg.models import Company, ProvenanceValue  # noqa: E402

TODAY = date(2026, 12, 10)
PRESS = "https://news.example/press"
GROUNDED = "gemini_grounded_search"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(coverage, "ENABLED", True)
    monkeypatch.setattr(research, "log_event", lambda *a, **k: None)


def company(**outcomes) -> Company:
    return Company(domain="acme.com", name="Acme", research_outcomes=dict(outcomes))


def accepted(value):
    return {"status": "accepted_and_mapped", "value": value, "source_url": PRESS}


def leader(name, title, method=GROUNDED, **extra):
    return {"field": "leadership", "claim": {"name": name, "title": title}, "evidence_key": f"k-{name}",
            "source_url": PRESS, "verification_method": method, **extra}


def names(c: Company) -> set[str]:
    return {recency._claim_of(i)["name"] for i in recency.leaders(c)}


# --- searching ----------------------------------------------------------------------------

def test_search_instructions_name_the_company_and_the_date():
    text = coverage.search_rules(company(), "profile", today=TODAY)
    assert "today is 2026-12-10" in text and '"Acme" (acme.com)' in text
    assert '"Acme" new CFO OR CTO 2026' in text and "Never search a bare operator" in text
    assert "could not be read" not in text


def test_a_new_brand_and_an_owner_are_searched_for_too():
    c = company(_identity={"rebrand": {"new_name": "Zenbrand"}}, parent_company=accepted("BigCloud"))
    text = coverage.search_rules(c, "financials", today=TODAY)
    assert '"Zenbrand" "Acme" 2026' in text
    assert "owned by BigCloud" in text and "never BigCloud's headcount" in text


@pytest.mark.parametrize("status", ["challenged", "unreachable", "redirected_off_domain"])
def test_a_blocked_site_sends_the_search_elsewhere(status):
    text = coverage.search_rules(company(), "profile", site_status=status, today=TODAY)
    assert "own website could not be read" in text and "press releases" in text


def test_later_stages_are_told_what_earlier_ones_found():
    c = company(parent_company=accepted("BigCloud"), founders=accepted(["Ann Lee"]),
                legal_name={"status": "searched_but_not_found"})
    c.research_evidence = [leader("Bo Chan", "CEO")]
    known = research._known_facts_text(c)
    assert "BigCloud" in known and "Ann Lee" in known and "Bo Chan (CEO)" in known


# --- planning the follow-up ---------------------------------------------------------------

def test_the_plan_asks_for_missing_roles_changes_ownership_and_missing_facts():
    c = company(headquarters={"status": "searched_but_not_found"}, description=accepted("Acme sells widgets."))
    c.research_evidence = [leader("Bo Chan", "Chief Executive Officer")]
    chosen = coverage.plan(c, today=TODAY)
    asked = " ".join(chosen.questions)
    assert "CFO" in asked and "CTO or CIO" in asked and "CEO," not in asked.split("?")[0]
    assert {"leadership_changes", "ownership", "funding", "hiring"} <= set(chosen.topics)
    assert "headquarters" in chosen.fields and "description" not in chosen.fields
    assert len(chosen.fields) <= coverage.MAX_FIELDS


def test_a_blocked_site_puts_what_the_site_would_have_said_first():
    chosen = coverage.plan(company(), site_status="challenged", today=TODAY)
    assert chosen.fields[:3] == ("description", "services", "headquarters")
    assert "missing_fields_site_blocked" in chosen.topics


def test_recent_funding_is_not_asked_about_again():
    c = company(funding_rounds=accepted(["Series C $50M, March 2026"]))
    assert "funding" not in coverage.plan(c, today=TODAY).topics
    old = company(funding_rounds=accepted(["Series A $5M, March 2019"]))
    chosen = coverage.plan(old, today=TODAY)
    assert "funding" in chosen.topics and "2019" in " ".join(chosen.questions)


def test_names_awaiting_confirmation_are_asked_about():
    c = company(leadership={"status": "accepted_and_mapped",
                            "unconfirmed_people": [leader("Old Hand", "CFO", "model_reported")]})
    assert "Old Hand (CFO)" in " ".join(coverage.plan(c, today=TODAY).questions)


# --- checking recent changes --------------------------------------------------------------

def change(kind, statement, **extra):
    return {"type": kind, "statement": statement, "source_url": PRESS, **extra}


def apply(c, items, segments=()):
    return recency.apply_changes(c, items, supports={PRESS: list(segments)}, today=TODAY)


APPOINTED = "Acme appointed Dana Fox as Chief Financial Officer in October 2026."


def test_a_grounded_appointment_adds_the_person_with_the_date():
    c = company()
    c.research_evidence = [leader("Bo Chan", "CEO")]
    got = apply(c, [change("executive", APPOINTED, person="Dana Fox", role="Chief Financial Officer",
                           date="2026-10")], [APPOINTED])
    assert got[0]["verification"] == GROUNDED and got[0]["recent"]
    assert names(c) == {"Bo Chan", "Dana Fox"}
    assert next(i for i in recency.leaders(c) if i["claim"]["name"] == "Dana Fox")["appointed"] == "2026-10"


def test_an_unsupported_appointment_waits_for_confirmation_beside_known_leaders():
    c = company()
    c.research_evidence = [leader("Bo Chan", "CEO")]
    apply(c, [change("executive", APPOINTED, person="Dana Fox", role="Chief Financial Officer", date="2026-10")])
    assert names(c) == {"Bo Chan"}
    assert c.research_outcomes["leadership"]["unconfirmed_people"][0]["claim"]["name"] == "Dana Fox"


def test_with_no_leader_at_all_a_reported_one_is_shown_as_model_reported():
    c = company()
    apply(c, [change("executive", APPOINTED, person="Dana Fox", role="Chief Financial Officer")])
    assert names(c) == {"Dana Fox"}
    assert recency.leaders(c)[0]["model_reported"] and recency.leaders(c)[0]["confidence"] == "low"


def test_a_source_sentence_without_the_role_does_not_ground_it():
    c = company()
    got = apply(c, [change("executive", APPOINTED, person="Dana Fox", role="Chief Financial Officer")],
                ["Dana Fox spoke at an Acme event."])
    assert got[0]["verification"] == "model_reported"


@pytest.mark.parametrize("bad", [
    change("funding", "Otherfirm raised $5M in May 2026.", date="2026-05", amount="$5M"),       # not this company
    change("funding", "Acme raised $5M.", amount="$5M"),                                          # no date
    change("funding", "Acme raised $5M in May 2027.", date="2027-05", amount="$5M"),             # in the future
    {"type": "funding", "statement": "Acme raised $5M in May 2026.", "date": "2026-05"},         # no source
    change("rumour", "Acme may be sold.", date="2026-05"),                                        # unknown kind
    change("executive", "Acme has a new leader.", date="2026-05"),                                # nobody named
])
def test_unusable_changes_are_dropped(bad):
    c = company()
    assert apply(c, [bad]) == [] and recency.changes(c) == []


def test_only_a_grounded_departure_retires_someone_and_the_record_is_kept():
    left = "Bo Chan stepped down as Acme CEO in September 2026."
    item = change("departure", left, person="Bo Chan", role="CEO", date="2026-09")
    c = company(leadership={"status": "accepted_and_mapped", "evidence_keys": ["k-Bo Chan"]})
    c.research_evidence = [leader("Bo Chan", "CEO")]
    apply(c, [item])
    assert names(c) == {"Bo Chan"}
    apply(c, [item], [left])
    assert names(c) == set()
    assert c.research_outcomes["leadership"]["superseded_people"][0]["claim"]["name"] == "Bo Chan"


def test_the_companys_own_page_outranks_a_reported_departure():
    left = "Bo Chan stepped down as Acme CEO in September 2026."
    c = company()
    c.research_evidence = [leader("Bo Chan", "CEO", "official_site_fetch")]
    apply(c, [change("departure", left, person="Bo Chan", role="CEO", date="2026-09")], [left])
    assert names(c) == {"Bo Chan"}


# --- one office, one holder ---------------------------------------------------------------

def test_the_companys_page_decides_between_two_holders_of_an_office():
    c = company()
    c.research_evidence = [leader("Old Hand", "Chief Information Security Officer"),
                           leader("New Face", "CISO", "official_site_fetch")]
    assert recency.resolve_offices(c) == []
    assert names(c) == {"New Face"}
    assert "company's own page" in c.research_outcomes["leadership"]["superseded_people"][0]["superseded_reason"]


def test_a_recent_dated_appointment_decides_when_the_site_is_silent(monkeypatch):
    c = company()
    recent = recency.today_date().replace(day=1).isoformat()      # the code's own clock (UTC), not the computer's
    c.research_evidence = [leader("Old Hand", "CFO"), leader("New Face", "Chief Financial Officer", appointed=recent)]
    recency.resolve_offices(c)
    assert names(c) == {"New Face"}


def test_without_anything_to_decide_both_stay_and_the_conflict_is_recorded():
    c = company(leadership={"status": "accepted_and_mapped"})
    c.research_evidence = [leader("Old Hand", "CFO"), leader("New Face", "Chief Financial Officer")]
    conflicts = recency.resolve_offices(c)
    assert names(c) == {"Old Hand", "New Face"} and conflicts[0]["office"] == "CFO"
    assert "Old Hand" in " ".join(coverage.plan(c, today=TODAY).questions)


@pytest.mark.parametrize("title", ["Co-CEO", "Field CTO", "Deputy CFO", "Former CEO", "CTO, EMEA",
                                   "Chief of Staff to the CEO", "Interim CFO"])
def test_titles_that_do_not_hold_the_office_never_displace_anyone(title):
    assert recency.offices_of(title) == []


def test_a_founder_who_is_chief_executive_holds_the_office():
    assert recency.offices_of("Co-Founder and CEO") == ["CEO"]


# --- ownership and funding ----------------------------------------------------------------

def private_company_with(**outcomes) -> Company:
    c = company(**outcomes)
    c.company_type = ProvenanceValue(value="Private Company", source="x", url=PRESS, fetched_at="2026-01-01",
                                     method="reported", confidence="high")
    c.funding = ProvenanceValue(value="$40M Series B (2018)", source="x", url=PRESS, fetched_at="2026-01-01",
                                method="reported", confidence="high")
    return c


def test_an_owner_is_shown_beside_a_stored_company_type_without_changing_it():
    c = private_company_with(parent_company=accepted("BigCloud"))
    recency.reconcile(c, TODAY)
    assert c.research_outcomes["_ownership"]["parent"] == "BigCloud"
    assert c.company_type.value == "Private Company"                     # scoring reads this: untouched
    assert recency.display_note(c, "company_classification", "Private Company") \
        == "Private Company · now owned by BigCloud"


def test_a_newer_deal_is_shown_beside_old_funding_without_changing_it():
    c = private_company_with(valuation=accepted("over $3 billion (May 2024)"))
    recency.reconcile(c, TODAY)
    assert c.research_outcomes["_latest_funding"]["date"].startswith("2024-05")
    assert c.funding.value == "$40M Series B (2018)"
    assert "newer (2024-05)" in recency.display_note(c, "funding", c.funding.value)


@pytest.mark.parametrize("stored, rounds", [
    ("$150 million Series D", ["23 Jul 2025, Series D, $150M", "Series C, $110M, October 2022"]),
    ("$200 million in Series C funding", ["$200M Series C in December 2022"]),
    ("$75 million", ["$75M led by Example Ventures, May 2025"]),
])
def test_another_record_of_the_stored_round_is_not_called_newer(stored, rounds):
    c = private_company_with(funding_rounds=accepted(rounds))
    c.funding.value = stored
    assert recency.latest_funding(c, TODAY) is None


def test_a_later_round_than_an_undated_stored_one_is_found_through_its_date():
    c = private_company_with(funding_rounds=accepted(["Series G, $14.3B, June 2025", "Series F, $1B, May 2024"]))
    c.funding.value = "$1 billion Series F"
    event = recency.latest_funding(c, TODAY)
    assert event["date"].startswith("2025-06") and "Series G" in event["text"]


@pytest.mark.parametrize("stored, event, newer", [
    ("$1 billion Series F", "Series G, $14.3B, Jun 12, 2025", True),
    ("$20M Series C", "Series B, $5M, March 2025", False),
])
def test_round_letters_order_rounds_when_no_date_is_held(stored, event, newer):
    c = private_company_with(funding_rounds=accepted([event]))
    c.funding.value = stored
    assert (recency.latest_funding(c, TODAY) is not None) is newer


def test_nothing_is_called_newer_than_a_value_that_cannot_be_dated():
    c = private_company_with(funding_rounds=accepted(["Series B, $20M, March 2025"]))
    c.funding.value = "backed by private investors"
    assert recency.latest_funding(c, TODAY) is None


def test_current_funding_gets_no_note():
    c = private_company_with()
    recency.reconcile(c, TODAY)
    assert "_latest_funding" not in c.research_outcomes
    assert recency.display_note(c, "funding", "$40M Series B (2018)") == "$40M Series B (2018)"


def test_the_companys_own_purchases_do_not_give_it_an_owner():
    c = company()
    apply(c, [change("acquisition", "Acme acquired Tinyco in May 2026.", acquirer="Acme", date="2026-05")])
    assert recency.ownership(c, TODAY) is None


def test_a_third_party_job_count_is_labelled_beside_the_live_one():
    c = company(_job_intelligence={"open_roles": 2})
    shown = recency.display_note(c, "hiring_trends", "Acme has 33 open jobs.")
    assert "third-party figure" in shown and "2 current openings" in shown


def test_the_dossier_shows_the_owner_note():
    c = private_company_with(parent_company=accepted("BigCloud"))
    c.research_outcomes["company_classification"] = {"status": "accepted_and_mapped"}
    recency.reconcile(c, TODAY)
    built = dossier.build_dossier(c)
    shown = [e["display"] for s in built["sections"] for e in s.get("entries") or []
             if e.get("field") == "company_classification"]
    assert shown == ["Private Company · now owned by BigCloud"]


# --- the whole flow with a fake provider --------------------------------------------------

def _install(monkeypatch, follow_up: dict):
    prompts: list[str] = []

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                prompt = kwargs["contents"]
                prompts.append(prompt)
                if "FOLLOW-UP INVESTIGATION" in prompt:
                    return t2._response(json.dumps(follow_up))
                return t2._response(json.dumps(t2._payload_for(prompt)))

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(research, "PAGE_RECOVERY", False)
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)
    monkeypatch.setattr("csg.discovery.gemini_keys.make_gemini_client", lambda _key: FakeClient())
    return prompts


def test_one_follow_up_is_made_and_a_company_costs_at_most_five_requests(monkeypatch):
    reported = {"recent_changes": [change("layoffs", "Acme laid off 20 staff in October 2026.", date="2026-10")]}
    prompts = _install(monkeypatch, reported)
    c = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(c))

    follow_ups = [p for p in prompts if "FOLLOW-UP INVESTIGATION" in p]
    assert len(follow_ups) == 1 and len(prompts) <= 5
    assert '"recent_changes"' in follow_ups[0]
    assert all("SEARCHING (today is" in p for p in prompts)
    assert c.research_outcomes[coverage.KEY]["completed"]
    assert recency.changes(c)[0]["type"] == "layoffs"
    reloaded = Company.model_validate(c.model_dump(mode="json"))       # as a checkpoint restores it
    assert recency.changes(reloaded) == recency.changes(c)


def test_the_follow_up_cannot_overwrite_a_field_it_was_not_asked_about(monkeypatch):
    volunteered = {"industry": "Mining", "industry_source_url": PRESS, "industry_excerpt": "Mining",
                   "recent_changes": []}
    _install(monkeypatch, volunteered)
    c = Company(domain="acme.com", name="Acme")
    asyncio.run(research.enrich_company_firmographics(c))
    assert c.industry != "Mining"


def test_switched_off_nothing_is_added(monkeypatch):
    prompts = _install(monkeypatch, {})
    monkeypatch.setattr(coverage, "ENABLED", False)
    asyncio.run(research.enrich_company_firmographics(Company(domain="acme.com", name="Acme")))
    assert not any("FOLLOW-UP INVESTIGATION" in p or "SEARCHING (today is" in p for p in prompts)


# --- resuming without paying twice ----------------------------------------------------

def test_a_saved_reply_is_reused_when_the_run_resumes_on_a_later_day():
    from csg.discovery import reply_journal

    def asked(today):
        c = company()
        chosen = coverage.plan(c, site_status="challenged", today=today)
        return (coverage.question_block(c, chosen)
                + coverage.search_rules(c, "profile", site_status="challenged", today=today))

    monday, next_year = asked(date(2026, 12, 10)), asked(date(2027, 1, 4))
    assert monday != next_year
    assert reply_journal._digest(monday) == reply_journal._digest(next_year)
    assert reply_journal._digest(monday) != reply_journal._digest(monday.replace("Acme", "Otherfirm"))


@pytest.mark.parametrize("nothing_missing", [True, False])
def test_a_finished_follow_up_is_not_bought_again_on_resume(monkeypatch, nothing_missing):
    if nothing_missing:                       # it then asks only about recent changes
        monkeypatch.setattr(coverage, "_VALUABLE", ())
    prompts = _install(monkeypatch, {"recent_changes": []})
    saved: list[Company] = []
    first = Company(domain="acme.com", name="Acme")

    def checkpoint(stage, reason):
        if stage == research.GAP_FILL_STAGE:  # what the worker would have stored
            saved.append(Company.model_validate(first.model_dump(mode="json")))

    asyncio.run(research.enrich_company_firmographics(first, stage_callback=checkpoint))
    bought = len(prompts)
    done = research.completed_enrichment_stages(saved[0])
    assert research.GAP_FILL_STAGE in done
    asyncio.run(research.enrich_company_firmographics(saved[0], resume_stages=done))
    assert not [p for p in prompts[bought:] if "FOLLOW-UP INVESTIGATION" in p]


def test_settled_fields_are_stripped_from_a_follow_up_reply():
    c = company(industry=accepted("Software"), headquarters={"status": "searched_but_not_found"})
    data = {"industry": "Mining", "industry_source_url": PRESS, "headquarters": "Austin, TX",
            "research_evidence": [{"field": "industry"}, {"field": "headquarters"}]}
    kept = research._without_settled_fields(c, data, ("headquarters",))
    assert "industry" not in kept and "industry_source_url" not in kept and kept["headquarters"]
    assert kept["research_evidence"] == [{"field": "headquarters"}]
