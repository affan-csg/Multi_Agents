"""Checking high-value claims against the pages they cite.

Every company, person, page and number here is invented; nothing is fetched
from the network.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from csg import claim_matching as cm
from csg import evidence_strength, handoff, page_confirmation, snapshots
from csg.discovery import site_profile
from csg.models import Company, JobPosting
from csg.research_assessment_generation import _company_research_evidence

# Evidence lapses against the real date, so "read now" must mean now.
NOW = datetime.now(timezone.utc)
SITE = "https://zentrix.example"
FILLER = "<p>" + "Zentrix builds workflow software for finance teams around the world. " * 12 + "</p>"


def page(body: str, title: str = "Zentrix - About", *, filler: str = FILLER) -> str:
    return f"<html><head><title>{title}</title></head><body>{body}{filler}</body></html>"


class Fetcher:
    """Serves canned pages; anything else is a 404."""

    def __init__(self, pages=None):
        self.pages = pages or {}
        self.requested: list[str] = []

    async def fetch(self, url, **_options):
        self.requested.append(url)
        found = self.pages.get(url)
        if found is None:
            return site_profile.FetchedPage(url=url, status=404)
        if isinstance(found, site_profile.FetchedPage):
            return found
        if found == "hang":
            await asyncio.sleep(30)
        return site_profile.FetchedPage(url=url, status=200, body=found, content_type="text/html")

    async def __aexit__(self, *_exc):
        return None


def evidence(field, value, url, *, tier=1, key=None):
    return {
        "evidence_key": key or f"{field}:{url}:{value}", "field": field, "criterion": f"company_{field}",
        "claim": value if field == "leadership" else {field: value}, "source_url": url,
        "source_tier": tier, "confidence": "high", "evidence_type": "direct",
        "excerpt": "model wording", "retrieved_at": NOW.isoformat(),
    }


def company(*items, **extra) -> Company:
    outcomes = {item["field"]: {"status": "accepted_and_mapped"} for item in items}
    return Company(domain="zentrix.example", name="Zentrix", research_evidence=list(items),
                   research_outcomes=outcomes, **extra)


def confirm(target: Company, pages=None, *, fetcher=None, **options):
    fetcher = fetcher or Fetcher(pages)

    async def run():
        async with page_confirmation.PageReader(fetcher) as reader:
            options.setdefault("now", NOW)
            return await page_confirmation.confirm_company(target, reader, **options)

    return asyncio.run(run()), fetcher


def grade(target: Company, field: str) -> str:
    return evidence_strength.accepted_field_strength(target.model_dump(mode="json"), field)


def check(target: Company, index: int = 0) -> dict:
    return target.research_evidence[index]["page_check"]


def leader(name="Mara Quill", title="Chief Executive Officer", url=f"{SITE}/about", tier=1):
    return evidence("leadership", {"name": name, "title": title}, url, tier=tier)


# --- successful confirmation ------------------------------------------------------

def test_a_page_that_states_the_claim_confirms_it_and_records_how():
    target = company(leader())
    report, _ = confirm(target, {f"{SITE}/about": page("<h3>Mara Quill</h3><p>CEO &amp; Co-Founder</p>")})
    record = check(target)
    assert record["result"] == cm.CONFIRMED and record["http_status"] == 200
    assert record["source_url"] == record["final_url"] == f"{SITE}/about"
    assert "Mara Quill" in record["values"][0]["excerpt"] and record["checked_at"] == NOW.isoformat()
    assert grade(target, "leadership") == "page_confirmed"
    assert report["claim_grades"]["page_confirmed"] == 1


@pytest.mark.parametrize("field,value,body", [
    ("funding", "$150 million Series D", "<p>Zentrix raised $150M in its Series D round.</p>"),
    ("employee_range", "1,000-1,400", "<p>Zentrix has 1,200 employees across four offices.</p>"),
    ("headquarters", {"city": "Leeds", "country": "UK"}, "<p>Zentrix is headquartered in Leeds, UK.</p>"),
    ("parent_company", "Orbital Group", "<p>Zentrix was acquired by Orbital Group in May.</p>"),
    ("legal_name", "Zentrix Systems, Inc.", "<footer>Zentrix Systems Inc.</footer>"),
    ("technology_stack", ["Kubernetes"], "<p>At Zentrix we use Kubernetes for every service.</p>"),
])
def test_high_value_claims_are_confirmed_from_page_text(field, value, body):
    target = company(evidence(field, value, f"{SITE}/about"))
    confirm(target, {f"{SITE}/about": page(body)})
    assert check(target)["result"] == cm.CONFIRMED, check(target)
    assert grade(target, field) == "page_confirmed"


def test_current_postings_confirm_hiring_and_technology_without_a_request():
    postings = [JobPosting(domain="zentrix.example", external_id=str(n), title=t, url=f"{SITE}/jobs/{n}",
                           practice_areas=["platform"], description="You have experience with Terraform.")
                for n, t in enumerate(["Platform Engineer", "Data Engineer"])]
    target = company(evidence("open_roles", ["Platform Engineer"], "https://news.example/a", tier=4),
                     evidence("technology_stack", ["Terraform"], "https://news.example/b", tier=4))
    _, fetcher = confirm(target, postings=postings, aliases=[])
    assert fetcher.requested == []
    assert check(target)["values"][0]["confirmed_by_url"] == f"{SITE}/jobs/0"
    assert grade(target, "open_roles") == grade(target, "technology_stack") == "page_confirmed"


# --- contradiction -------------------------------------------------------------------

@pytest.mark.parametrize("item,body,reason", [
    (leader(), "<h3>Devon Pike</h3><p>CEO</p>", "somebody else"),
    (leader(), "<p>Mara Quill, former Chief Executive Officer of Zentrix, now advises.</p>", "former"),
    (evidence("funding", "$150 million Series D", f"{SITE}/about"),
     "<p>Zentrix raised $90 million in Series D funding.</p>", "different amount"),
    (evidence("employee_range", "5000-6000", f"{SITE}/about"),
     "<p>Zentrix has 120 employees.</p>", "different headcount"),
    (evidence("headquarters", {"city": "Leeds"}, f"{SITE}/about"),
     "<p>Zentrix is headquartered in Bristol.</p>", "different headquarters"),
])
def test_a_page_that_disagrees_contradicts_the_claim(item, body, reason):
    target = company(item)
    report, _ = confirm(target, {f"{SITE}/about": page(body)})
    assert check(target)["result"] == cm.CONTRADICTED and reason in check(target)["reason"]
    assert grade(target, item["field"]) == "contradicted"
    assert report["contradicted_fields"] == [item["field"]]
    codes = {r["code"] for r in handoff.research_reasons(target)}
    assert "research_contradicted_by_source" in codes


def test_one_authoritative_contradiction_outweighs_a_confirmation():
    target = company(leader(), leader(url=f"{SITE}/old"))
    confirm(target, {f"{SITE}/about": page("<p>Mara Quill is our Chief Executive Officer.</p>"),
                     f"{SITE}/old": page("<p>Mara Quill stepped down as Chief Executive Officer.</p>")})
    assert grade(target, "leadership") == "contradicted"


# --- unavailable pages -----------------------------------------------------------------

@pytest.mark.parametrize("served,failure", [
    (None, "http_404"),
    (site_profile.FetchedPage(url=f"{SITE}/about", status=200, error="invalid_content_type"),
     "invalid_content_type"),
    (site_profile.FetchedPage(url=f"{SITE}/about", error="non_public_address: x"), "non_public_address"),
    ("<html><body><p>Just a moment...</p><div id='cf-chl'></div></body></html>", "bot_challenge"),
    ("<html><body><script>render()</script></body></html>", "no_readable_text"),
    ("hang", "timeout"),
])
def test_an_unread_page_neither_confirms_nor_refutes(served, failure):
    target = company(leader())
    fetcher = Fetcher({f"{SITE}/about": served} if served is not None else {})

    async def run():
        async with page_confirmation.PageReader(fetcher, page_timeout=0.2) as reader:
            await page_confirmation.confirm_company(target, reader, now=NOW, aliases=[])

    asyncio.run(run())
    assert check(target)["result"] == cm.UNAVAILABLE and check(target)["reason"] == failure
    # grounded as before: reading nothing changes no grade
    assert grade(target, "leadership") == "grounded_authoritative"


def test_a_page_barred_by_robots_is_not_read():
    target = company(leader())
    _, fetcher = confirm(target, {
        f"{SITE}/robots.txt": "User-agent: *\nDisallow: /about",
        f"{SITE}/about": page("<p>Mara Quill is Chief Executive Officer.</p>")}, aliases=[])
    assert check(target)["reason"] == "blocked_by_robots"
    assert f"{SITE}/about" not in fetcher.requested


@pytest.mark.parametrize("body", [
    "<html><head><title>Zentrix</title></head><body><p>Zentrix.</p></body></html>",
    page("<p>Our team.</p><script>var t = 'Mara Quill';</script>"),
])
def test_a_thin_or_script_rendered_page_cannot_rule_a_claim_out(body):
    target = company(leader())
    confirm(target, {f"{SITE}/about": body}, aliases=[])
    assert check(target)["result"] == cm.INCONCLUSIVE
    assert grade(target, "leadership") == "grounded_authoritative"


# --- redirects ----------------------------------------------------------------------

def _safe_fetcher(monkeypatch, routes):
    monkeypatch.setattr(site_profile, "_resolve_public_ips_sync", lambda host: ["93.184.216.34"])

    def handle(request):
        url = f"https://{request.headers['host']}{request.url.path}"
        status, extra = routes.get(url, (404, ""))
        if status in (301, 302):
            return httpx.Response(status, headers={"location": extra})
        return httpx.Response(status, headers={"content-type": "text/html"}, text=extra)

    return site_profile.SafeSiteFetcher(transport=httpx.MockTransport(handle), per_host_delay=0)


def test_a_rebrand_redirect_is_followed_and_the_new_site_counts_as_the_companys(monkeypatch):
    new = "https://zentrix.example2"
    fetcher = _safe_fetcher(monkeypatch, {
        "https://zentrix.example/": (301, new + "/"),
        "https://zentrix.example": (301, new + "/"),
        f"{SITE}/about": (301, new + "/about"),
        new + "/": (200, page("<p>Home.</p>", "Zentrix")),
        new + "/about": (200, page("<p>Mara Quill is our Chief Executive Officer.</p>")),
    })
    target = company(leader())
    report, _ = confirm(target, fetcher=fetcher)
    record = check(target)
    assert report["aliases"] == ["zentrix.example2"]
    assert record["redirected"] and record["final_url"] == new + "/about"
    assert record["publisher_tier"] == 1 and record["result"] == cm.CONFIRMED


def test_a_redirect_to_an_unrelated_site_does_not_confirm(monkeypatch):
    other = "https://parked.example/"
    fetcher = _safe_fetcher(monkeypatch, {
        f"{SITE}/about": (302, other),
        other: (200, page("<p>This domain is for sale. " + "Buy domains today. " * 60 + "</p>",
                          "Domain marketplace", filler="")),
    })
    target = company(leader())
    confirm(target, fetcher=fetcher, aliases=[])
    assert check(target)["result"] == cm.IRRELEVANT and check(target)["redirected"]
    assert grade(target, "leadership") == "unsupported"


def test_a_redirect_to_a_private_address_is_refused(monkeypatch):
    fetcher = _safe_fetcher(monkeypatch, {f"{SITE}/about": (302, "http://127.0.0.1/admin")})
    target = company(leader())
    confirm(target, fetcher=fetcher, aliases=[])
    assert check(target)["result"] == cm.UNAVAILABLE
    assert check(target)["reason"] == "non_public_address"


# --- irrelevant pages and unsupported claims --------------------------------------

def test_a_page_about_something_else_supports_nothing():
    url = "https://www.crunchbase.com/x"
    other = page("<p>Mara Quill is Chief Executive Officer of Borealis.</p>", "Borealis profile",
                 filler="<p>" + "Borealis ships freight. " * 40 + "</p>")
    target = company(leader(url=url, tier=3))
    confirm(target, {url: other}, aliases=[])
    assert check(target)["result"] == cm.IRRELEVANT and grade(target, "leadership") == "unsupported"


@pytest.mark.parametrize("item,body", [
    (leader(), "<p>Our leadership page is being updated.</p>"),
    (leader(), "<p>Mara Quill spoke at our Zentrix summit.</p>"),
    # the role belongs to the next person, not this one
    (leader("Devon Pike", "CEO"), "<p>Our CEO, Mara Quill, Devon Pike, Chief Marketing Officer.</p>"),
    (leader(), "<p>Mara Quill, CEO of Borealis, advises Zentrix.</p>"),
    (evidence("funding", "$900 million", f"{SITE}/about"),
     "<p>Zentrix raised money at a $900 million valuation.</p>"),
    (evidence("employee_range", "10000", f"{SITE}/about"),
     "<p>Zentrix serves companies with 10,000 employees.</p>"),
    (evidence("parent_company", "Orbital Group", f"{SITE}/about"), "<p>Nothing about ownership.</p>"),
])
def test_a_read_page_that_does_not_state_the_claim_leaves_it_unsupported(item, body):
    target = company(item)
    confirm(target, {f"{SITE}/about": page(body)}, aliases=[])
    assert check(target)["result"] in (cm.NOT_STATED, cm.CONTRADICTED), check(target)
    assert grade(target, item["field"]) not in evidence_strength.SUPPORTED_CLASSES


def test_an_unsupported_claim_is_never_a_verified_fact():
    target = company(leader("Noor Vale", "Chief Technology Officer"))
    before = target.research_outcomes["leadership"]["status"]
    confirm(target, {f"{SITE}/about": page("<p>Nobody is named.</p>")}, aliases=[])
    assert target.research_outcomes["leadership"]["status"] == before  # stored research is not rewritten
    assert evidence_strength.page_refutation(target.model_dump(mode="json"), "leadership") == "unsupported"
    assert handoff.citable_facts(target) is None
    assert [row.evidence_status for row in _company_research_evidence(
        target.model_copy(update={"research_evidence": [
            {**target.research_evidence[0], "criterion": "company_leadership"}]}))] == ["inferred"]
    detail = handoff.research_reasons(target)[0]["detail"]
    assert "leadership" in detail


def test_one_unsupported_value_keeps_the_whole_list_from_counting():
    target = company(leader(), leader("Noor Vale", "CTO"))
    confirm(target, {f"{SITE}/about": page("<p>Mara Quill is our Chief Executive Officer.</p>")}, aliases=[])
    assert grade(target, "leadership") == "partly_unsupported"


def test_a_low_authority_page_cannot_confirm_or_contradict():
    url = "https://blog.example/post"
    target = company(evidence("funding", "$40 million Series B", url, tier=4))
    confirm(target, {url: page("<p>Zentrix raised $40 million in Series B funding.</p>")}, aliases=[])
    assert check(target)["result"] == cm.LOW_AUTHORITY and grade(target, "funding") == "weak"
    target = company(evidence("funding", "$40 million Series B", url, tier=4))
    confirm(target, {url: page("<p>Zentrix raised $5 million in Series B funding.</p>")}, aliases=[])
    assert check(target)["result"] == cm.INCONCLUSIVE


def test_an_established_publisher_read_and_matching_raises_a_weak_fact():
    url = "https://en.wikipedia.org/wiki/Zentrix"
    target = company(evidence("funding", "$40 million Series B", url, tier=3))
    assert grade(target, "funding") == "weak"
    confirm(target, {url: page("<p>Zentrix raised $40 million in a Series B round.</p>")}, aliases=[])
    assert grade(target, "funding") == "page_confirmed"


def test_a_source_that_was_read_and_failed_no_longer_corroborates():
    items = (evidence("parent_company", "Orbital Group", "https://www.reuters.com/a", tier=3),
             evidence("parent_company", "Orbital Group", "https://techcrunch.com/b", tier=3))
    target = company(*items)
    assert grade(target, "parent_company") == "corroborated"
    silent = page("<p>Zentrix released a product.</p>")
    confirm(target, {"https://www.reuters.com/a": silent}, aliases=[])
    assert grade(target, "parent_company") == "weak"  # one reading publisher refuted, one unread


def test_free_text_is_never_declared_unsupported():
    target = company(evidence("hiring_trends", "Hiring is accelerating across platform teams",
                              f"{SITE}/about"))
    confirm(target, {f"{SITE}/about": page("<p>We are growing our platform group quickly.</p>")}, aliases=[])
    assert check(target)["result"] == cm.INCONCLUSIVE


# --- requests, limits and reuse --------------------------------------------------

def test_each_page_is_fetched_once_and_recent_checks_are_reused():
    items = (leader(), evidence("legal_name", "Zentrix Inc", f"{SITE}/about"))
    target = company(*items)
    pages = {f"{SITE}/about": page("<p>Mara Quill is Chief Executive Officer of Zentrix Inc.</p>")}
    _, fetcher = confirm(target, pages, aliases=[])
    assert fetcher.requested.count(f"{SITE}/about") == 1
    assert fetcher.requested.count(f"{SITE}/robots.txt") == 1
    first = check(target)
    report, again = confirm(target, pages, aliases=[], now=NOW + timedelta(days=2))
    assert again.requested == [] and report["checks_reused"] == 2 and check(target) == first
    _, later = confirm(target, pages, aliases=[], now=NOW + timedelta(days=8))
    assert f"{SITE}/about" in later.requested


def test_the_page_budget_leaves_the_rest_unchecked():
    items = [leader(url=f"{SITE}/{n}") for n in range(3)]
    target = company(*items)
    _, fetcher = confirm(target, aliases=[], max_pages=1)
    assert sum(not u.endswith("robots.txt") for u in fetcher.requested) == 1
    assert [check(target, n)["result"] for n in (1, 2)] == [cm.NOT_ATTEMPTED] * 2


def test_rejected_and_unrelated_fields_are_not_checked():
    target = company(leader(), evidence("services", "Consulting", f"{SITE}/s"))
    target.research_outcomes["leadership"] = {"status": "found_but_rejected"}
    _, fetcher = confirm(target, aliases=[])
    assert fetcher.requested == [] and not any("page_check" in e for e in target.research_evidence)


def test_a_snapshot_keeps_no_check_of_a_removed_person_record():
    target = company(leader("Rowan Moss", "Software Engineer"))
    confirm(target, {f"{SITE}/about": page("<p>Rowan Moss, Software Engineer.</p>")}, aliases=[])
    built = snapshots.build(target, [], assessment=None, contacts=[], as_of=NOW)
    assert "Rowan Moss" not in str(built.snapshot) and "page_check" not in str(
        built.snapshot["company"]["research_evidence"])


def test_founder_checks_never_store_page_text():
    item = evidence("founders", [{"name": "Mara Quill", "title": "Founder"}, "Rowan Moss"], f"{SITE}/about")
    target = company(item)
    confirm(target, {f"{SITE}/about": page("<p>Mara Quill, Founder. Rowan Moss founded Zentrix too.</p>")},
            aliases=[])
    assert all("excerpt" not in value for value in check(target)["values"])


# --- layouts and wordings found on real pages -----------------------------------

CARDS = ("<div><p>Lee Ortiz</p><p>General Manager and Cofounder</p><p>Priya Nand</p>"
         "<p>Distinguished Engineer and Cofounder</p><p>Omar Reyes</p>"
         "<p>VP of Business Development</p></div>")


@pytest.mark.parametrize("name,title", [
    ("Lee Ortiz", "General Manager and Cofounder"),
    ("Priya Nand", "Distinguished Engineer and Cofounder"),
    ("Omar Reyes", "VP of Business Development"),
])
def test_name_then_title_cards_are_read(name, title):
    target = company(leader(name, title))
    confirm(target, {f"{SITE}/about": page(CARDS)}, aliases=[])
    assert check(target)["result"] == cm.CONFIRMED


def test_a_card_never_gives_a_person_the_title_above_their_name():
    target = company(leader("Priya Nand", "General Manager and Cofounder"))
    confirm(target, {f"{SITE}/about": page(CARDS)}, aliases=[])
    assert check(target)["result"] == cm.INCONCLUSIVE


def test_markup_attributes_are_not_page_text():
    body = ('<div data-x=\'{"note":"<ref>Zentrix revenue $870 million</ref>"}\'>Overview</div>')
    target = company(evidence("revenue", "$870 million", f"{SITE}/about"))
    confirm(target, {f"{SITE}/about": page(body)}, aliases=[])
    assert check(target)["result"] == cm.NOT_STATED


@pytest.mark.parametrize("item,body,result", [
    (evidence("funding", "$3 Million", f"{SITE}/about"), "<p>$3 Million | December 2014</p>", cm.INCONCLUSIVE),
    (evidence("arr", "$50 million", f"{SITE}/about"), "<p>Zentrix raises $50 million.</p>", cm.NOT_STATED),
    (evidence("employee_range", 270, f"{SITE}/about"),
     "<p>Made up of 270 kind individuals, our team is everywhere.</p>", cm.INCONCLUSIVE),
    (evidence("open_roles", ["Sales", "Finance"], f"{SITE}/about"), "<p>Openings load below.</p>",
     cm.INCONCLUSIVE),
    (evidence("technology_stack", ["Node. js"], f"{SITE}/about"), "<p>At Zentrix we use Node.js.</p>",
     cm.CONFIRMED),
    (leader("Ira Bell", "Interim Chief Executive Officer"),
     "<h1>Zentrix appoints Noa Kerr as Chief Executive Officer</h1>"
     "<p>Ira Bell, who has led Zentrix as interim CEO, will assist.</p>", cm.CONTRADICTED),
])
def test_ambiguous_and_outdated_statements(item, body, result):
    target = company(item)
    confirm(target, {f"{SITE}/about": page(body)}, aliases=[])
    assert check(target)["result"] == result, check(target)


@pytest.mark.parametrize("title,areas,description,confirmed", [
    ("Account Executive", ["non_tech_ops"], "You have experience with Terraform.", False),
    ("Platform Engineer", ["platform"], "Our product integrates with Terraform.", False),
    ("Platform Engineer", ["platform"], "Five years of Terraform required.", True),
    ("Terraform Engineer", ["platform"], "", True),
])
def test_a_technology_counts_only_where_a_technical_posting_asks_for_it(title, areas, description, confirmed):
    posting = JobPosting(domain="zentrix.example", external_id="1", title=title, practice_areas=areas,
                         url=f"{SITE}/jobs/1", description=description)
    target = company(evidence("technology_stack", ["Terraform"], f"{SITE}/about"))
    confirm(target, postings=[posting], aliases=[])
    assert ("confirmed_by_url" in check(target)["values"][0]) is confirmed


@pytest.mark.parametrize("item,body,result", [
    (evidence("employee_range", "1,000-1,400", f"{SITE}/about"),
     "<div>Employees</div><div>1,000-1,400</div>", cm.CONFIRMED),
    (evidence("employee_range", "1200", f"{SITE}/about"), "<div>1,200</div><div>Employees</div>",
     cm.INCONCLUSIVE),
    (evidence("total_funding", "$566.5M", f"{SITE}/about"),
     "<div>Total Funding</div><div>$566.5M</div>", cm.CONFIRMED),
])
def test_fact_panels_are_read_label_then_figure(item, body, result):
    target = company(item)
    confirm(target, {f"{SITE}/about": page(body)}, aliases=[])
    assert check(target)["result"] == result, check(target)
