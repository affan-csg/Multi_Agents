"""Who is no customer of CSG's: the role rule of icp.yaml (unrelated_roles) and the free fit check before research
(csg/fit_screen.py). Invented names, no network, no model."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from csg import cli, db, discover, fit_screen, geo_scope, research_gate, scoring
from csg.config import load_config
from csg.discovery import serper_search as ss
from csg.discovery.base import SERPER_SEARCH, CompanyCandidate
from csg.models import Company, JobPosting
from test_region_replacement import Saved, go, inside, rounds, world  # noqa: F401
from test_serper_discovery import Web, google, on, row  # noqa: F401

CFG = load_config()
TECHNICAL = {a.key for a in CFG.practice_areas} - {"non_tech_ops"}


# --- the role rule ----------------------------------------------------------------------------

@pytest.mark.parametrize("title, department", [
    ("Civil Engineer", ""), ("Senior Civil Engineering Designer", "Engineering"), ("Mechanical Engineer", "Engineering"),
    ("Electrical Engineering Intern", "Internships"), ("Structural Engineer II", ""), ("Construction Project Manager", ""),
    ("Water Resources Engineer", ""), ("Manufacturing Engineer", "Engineering"), ("Hardware Engineer", ""),
    ("Propulsion Test Engineer", "Test"), ("RF Systems Engineer", "Engineering"), ("Reliability Engineer", "Plant"),
    ("Project Engineer", "Engineering"), ("Project Manager", "Civil Engineering"), ("Buyer", "Engineering"),
    ("Driver Training Engineer", ""), ("Transportation Infrastructure Engineer", "")])
def test_physical_engineering_and_trades_are_not_software_roles(title, department):
    assert not TECHNICAL & set(CFG.classify(title, department))


@pytest.mark.parametrize("title, department", [
    ("Software Engineer", "Engineering"), ("Software Engineer, Manufacturing Systems", "Manufacturing"),
    ("Embedded Software Engineer", "Hardware"), ("Firmware Engineer", "Electrical Engineering"),
    ("Site Reliability Engineer", ""), ("Data Engineer", "Construction"), ("Engineering Manager", ""),
    ("VP of Engineering", ""), ("Senior Engineer", "Engineering"), ("Cloud Engineer", "Civil Engineering"),
    ("Network Engineer", "Construction"), ("Product Manager", "Hardware"), ("Robotics Engineer", "Engineering"),
    ("Controls Software Engineer", "Engineering"), ("Business Analyst", "Construction"), ("QA Engineer", "Manufacturing"),
    ("IT Project Manager", "Construction"), ("DevOps Engineer", ""), ("Security Engineer", ""),
    ("Machine Learning Engineer", "Mechanical Engineering"), ("Systems Engineer", ""),
    ("Device Driver Engineer", ""), ("GPU Driver Engineer", "Hardware"), ("Solutions Engineer, Manufacturing", ""),
    ("Forward Deployed Engineer, Supply Chain", ""), ("Test Automation Engineer, Aerospace", "")])
def test_technical_roles_keep_exactly_what_they_had(title, department):
    labels = CFG.classify(title, department)
    assert labels == CFG._matches(title, department) and TECHNICAL & set(labels)


def test_an_operations_role_stays_one_and_a_file_without_the_block_changes_nothing():
    assert CFG.classify("Manufacturing Operations Engineer", "Plant") == ["non_tech_ops"]
    old = load_config()
    old.unrelated_roles = {}
    assert old.classify("Civil Engineer") == ["software_dev"]


NOW = db.utcnow()


def opening(title, department=None):
    made = JobPosting(domain="northwind.com", source="ats", external_id=title, title=title, department=department,
                      url="https://northwind.com/jobs/1", location="Atlanta, GA", posted_at=NOW - timedelta(days=50),
                      first_seen=NOW, last_seen=NOW)
    made.practice_areas = CFG.classify(title, department or "")
    return made


def test_a_civil_engineering_firm_is_no_longer_a_prospect_and_a_software_company_is():
    firm = Company(domain="northwind.com", name="Northwind", employee_count=300, hq_state="GA")
    civil = [opening(f"{kind} Engineer {n}", "Civil") for n in range(5) for kind in ("Civil", "Structural", "Water Resources")]
    assert scoring.evaluate(CFG, firm, civil, NOW).tier == "D"
    assert scoring.evaluate(CFG, firm, [opening(f"Software Engineer {n}", "Engineering") for n in range(15)], NOW).tier in "ABC"


# --- what a front page says -------------------------------------------------------------------

def page(title, description="", status=200):
    return SimpleNamespace(status=status, url="https://northwind.com/",
                           body=f"<html><title>{title}</title><meta content='{description}' name='description'></html>")


def candidate(source=SERPER_SEARCH, domain="northwind.com", **more):
    return CompanyCandidate(domain=domain, name="Northwind", source=source, discovered_at=NOW, **more)


class Site:
    """Every address answers with the same page; an exception is raised."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def fetch(self, url, **_kw):
        self.asked.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def judge(monkeypatch, answer, one=None, jobs=(), unread=None):
    """(why the company is left out or None, how many times its openings were looked for)."""
    looks = []

    async def look(company):
        looks.append(company.domain)
        if isinstance(jobs, Exception):
            raise jobs
        return CFG, company.model_copy(deep=True), SimpleNamespace(postings=list(jobs), hiring_signal="confirmed" if jobs else "unknown",
                                                                          outcome=None, notes=None, ledger={"inaccessible": unread})

    monkeypatch.setattr(research_gate, "look", look)
    monkeypatch.setattr(db, "is_validated_current_posting", lambda _p: True)
    one = one or candidate()
    return asyncio.run(fit_screen.screen([one], CFG, Site(answer))).get(one.domain), len(looks)


CIVIL = page("Northwind | Civil engineering firm", "Surveying and land planning in Georgia")


def test_another_business_with_no_suitable_opening_is_left_out_with_the_reason(monkeypatch):
    why, _ = judge(monkeypatch, CIVIL)
    assert why.code == fit_screen.OTHER_INDUSTRY and fit_screen.NOTHING_CONFIRMED in why.reason and "Civil engineer" in why.reason
    assert why.as_dict()["url"] == "https://northwind.com/" and "land planning" in why.as_dict()["excerpt"]
    why, _ = judge(monkeypatch, CIVIL, jobs=[opening("Civil Engineer"), opening("Land Surveyor")])
    assert "0 of its 2 open jobs are in a field CSG recruits for" in why.reason


@pytest.mark.parametrize("title", ["Software Engineer", "Data Engineer"])
def test_another_business_that_hires_technical_people_stays(monkeypatch, title):
    assert judge(monkeypatch, page("Northwind, a beverage manufacturer"), jobs=[opening(f"{title} {n}") for n in range(8)]) == (None, 1)


@pytest.mark.parametrize("said, more", [
    (page("Northwind | Software for civil engineering firms"), {}),                     # technology for that industry
    (page("Northwind builds payment tools"), {}),                                       # nothing says another business
    (page("Northwind Restaurants"), {"technical_opening": "Senior Software Engineer"}),  # an IT job in the results
    (page("", status=403), {}), (TimeoutError(), {})])
def test_what_costs_no_look_at_the_openings_and_stays(monkeypatch, said, more):
    assert judge(monkeypatch, said, candidate(**more)) == (None, 0)


def test_what_the_search_said_counts_when_the_page_says_nothing_of_technology(monkeypatch):
    told = candidate(other_industry="the search results")
    why, looks = judge(monkeypatch, page("", status=403), told)
    assert looks == 1 and "the search results" in why.reason
    assert judge(monkeypatch, page("Northwind | Cloud platform for growers"), told) == (None, 0)


@pytest.mark.parametrize("text", ["Microsoft Dynamics 365 partner", "Salesforce consulting and implementation",
                                  "Custom mobile app development", "Managed IT services in Atlanta"])
def test_a_consultancy_is_left_out_only_when_plain_searches_found_it(monkeypatch, text):
    why, looks = judge(monkeypatch, page(f"Northwind | {text}"))
    assert why.code == fit_screen.IT_SERVICES and looks == 0
    assert judge(monkeypatch, page(f"Northwind | {text}"), candidate("gemini_grounded")) == (None, 0)


@pytest.mark.parametrize("jobs", [[], [opening("Civil Engineer")]])
def test_job_pages_that_could_not_be_read_are_no_proof_unless_two_sources_name_another_business(monkeypatch, jobs):
    assert judge(monkeypatch, CIVIL, jobs=jobs, unread=1) == (None, 1)
    why, _ = judge(monkeypatch, CIVIL, candidate(other_industry="LinkedIn: Civil Engineering"), jobs=jobs, unread=1)
    assert fit_screen.NOT_READ in why.reason and "LinkedIn: Civil Engineering" in why.reason


def test_a_check_that_breaks_or_never_ends_keeps_the_company(monkeypatch, capsys):
    assert judge(monkeypatch, CIVIL, jobs=RuntimeError("down")) == (None, 1) and "down" in capsys.readouterr().out

    async def endless(_company):
        await asyncio.sleep(60)

    monkeypatch.setattr(fit_screen, "JOBS_SECONDS", 0.01)
    monkeypatch.setattr(fit_screen, "_hopeless", endless)
    assert asyncio.run(fit_screen.screen([candidate()], CFG, Site(CIVIL))) == {}


@pytest.mark.parametrize("title, it", [
    ("Senior Software Engineer", True), ("Cloud Engineer", True), ("SAP Business Analyst", True), ("Java Developer", True),
    ("Civil Engineer", False), ("Land Developer", False), ("Automation Engineer", False), ("Data Center Technician", False),
    ("Project Manager", False), ("Account Executive", False)])
def test_which_title_alone_is_it_work(title, it):
    assert fit_screen.it_opening(CFG, title) is it


# --- whole runs -------------------------------------------------------------------------------

def unfit(monkeypatch, *domains):
    asked = []

    async def screen(candidates, cfg, fetcher=None):
        asked.extend(c.domain for c in candidates)
        return {c.domain: fit_screen.Misfit(fit_screen.OTHER_INDUSTRY, "a brewery") for c in candidates if c.domain in domains}

    monkeypatch.setattr(fit_screen, "screen", screen)
    return asked


@pytest.mark.parametrize("value, plain, expected", [
    ("", True, True), ("", False, False), ("true", False, True), ("false", True, False), ("0", True, False)])
def test_it_is_on_only_with_plain_searches_unless_asked_for(monkeypatch, value, plain, expected):
    monkeypatch.setenv(fit_screen.SWITCH, value)
    assert fit_screen.enabled(plain) is expected


def test_a_run_that_google_searches_for_is_as_it_was(world, monkeypatch):
    monkeypatch.delenv(fit_screen.SWITCH)
    asked, world.rounds = unfit(monkeypatch, "one.com"), rounds("one two")
    assert go(world, 2).eligible_found == 2 and not asked


def test_an_unsuitable_company_is_replaced_named_and_never_researched_or_stored(world, monkeypatch, on):
    monkeypatch.delenv(fit_screen.SWITCH)
    asked, web = unfit(monkeypatch, "one.com"), Web(monkeypatch, "one two three")
    google(monkeypatch)
    stats = go(world, 2)
    assert stats.eligible_found == 2 and inside(world) == ["three.com", "two.com"] and "one.com" not in world.researched
    assert stats.excluded_before_discovery["unsuitable"] == 1 and sorted(asked) == ["one.com", "three.com", "two.com"]
    assert stats.left_out_by_fit == [{"domain": "one.com", "name": "One Works", "code": "other_industry", "reason": "a brewery"}]
    assert "do not fit: 1: one.com (a brewery)" in " ".join(cli._discovery_target_lines(stats))
    stats.pipeline = None
    assert stats.as_dict()["left_out_by_fit"] == stats.left_out_by_fit


def test_it_is_asked_before_anything_is_paid_to_place_the_company(world, monkeypatch):
    monkeypatch.setenv(fit_screen.SWITCH, "true")
    monkeypatch.setenv(discover.hq_screen.SWITCH, "true")
    paid = []

    async def silent(candidates, scope, **_kw):
        return {}

    async def look_up(candidates, scope, **_kw):
        paid.extend(c.domain for c in candidates)
        return {}

    unfit(monkeypatch, "one.com")
    monkeypatch.setattr(discover.hq_screen, "screen", silent)
    monkeypatch.setattr(discover.hq_lookup, "look_up", look_up)
    world.rounds = rounds("one two")
    go(world, 1)
    assert paid and "one.com" not in paid


def test_a_stored_company_is_not_judged_again(world, monkeypatch):
    world.rounds = rounds("one")
    go(world, 1, region="Nowhere At All")
    monkeypatch.setenv(fit_screen.SWITCH, "true")
    asked, world.rounds = unfit(monkeypatch, "one.com"), rounds("one two")
    go(world, 1, run_id="r2")
    assert "one.com" not in asked


def test_a_restart_keeps_who_was_left_out_and_does_not_ask_again(world, monkeypatch):
    monkeypatch.setenv(fit_screen.SWITCH, "true")
    asked, world.rounds, saved = unfit(monkeypatch, "one.com"), rounds("one two", "three"), Saved()
    first = go(world, 2, saved=saved)
    assert first.left_out_by_fit and saved["discovery"]["payload"]["discovery_stats"]["left_out_by_fit"] == first.left_out_by_fit
    assert "one.com" in discover._discovery_state(saved["discovery"]["payload"])["seen"]
    before = len(asked)
    again = go(world, 2, saved=saved)
    assert len(asked) == before and again.left_out_by_fit == first.left_out_by_fit


def test_only_companies_that_do_not_fit_never_say_that_the_region_ran_out(world, monkeypatch):
    monkeypatch.setenv(fit_screen.SWITCH, "true")
    names = [f"bad{n}" for n in range(6)]
    unfit(monkeypatch, *(f"{n}.com" for n in names))
    world.rounds = rounds(*names, "good")
    stats = go(world, 1)
    assert stats.eligible_found == 1 and inside(world) == ["good.com"] and len(stats.left_out_by_fit) == 6


# --- what the plain searches say of a company -------------------------------------------------

def test_a_company_every_result_calls_another_business_is_looked_up_last(monkeypatch, on):
    web = Web(monkeypatch, "one two three")

    def generate(prompt, *, kind, config):
        listed = re.findall(r"^(\d+)\. https://news\.example\.org/(\w+)$", prompt, re.M)
        import json
        return SimpleNamespace(text=json.dumps({"companies": [
            {"n": int(n), "name": f"{x.title()} Works", "kind": "other" if x == "one" else "own"} for n, x in listed]}))

    web.generate = generate
    provider = ss.SerperDiscovery(fetcher=None, cfg=CFG, run_id="r1", api_key="k")
    found = asyncio.run(provider.discover("GA", 3))
    assert {c.domain: c.other_industry for c in found} == {"one.com": "the search results", "two.com": None, "three.com": None}
    web.lookups.clear()
    assert web.searches


@pytest.mark.parametrize("text, label", [
    ("Industry: Civil Engineering ; Company size: 51-200 employees", "Civil Engineering"),
    ("Industry: Software Development ; Company size: 51-200 employees", None),
    ("Industry: Hospitals and Health Care ; Company size: 51-200 employees", None)])
def test_a_linkedin_industry_that_is_clearly_not_technology_is_read(text, label):
    found = ss._OTHER_LABEL.search(text)
    assert (found[1].strip() if found else None) == label
