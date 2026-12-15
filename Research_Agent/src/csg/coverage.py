"""What to ask, and how to search for it.

Two things go into the research prompts from here:

* search instructions built from this company's own identity (name, domain, a
  proven new brand, its owner), with today's date, and -- when its website
  cannot be read -- where else to look;
* the plan for the follow-up questions: what is still missing, what is old, and
  what disagrees. People are asked about in one request and the business in
  another, so neither takes the other's searches.

A follow-up never shows the model an earlier value to agree with, except a name
it must confirm or correct.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from . import recency, research_fields

ENABLED = os.environ.get("RESEARCH_COVERAGE_GAP", "true").lower() not in {"0", "false", "no"}
KEY = "_coverage_gap"
PEOPLE_KEY = "_coverage_people"
# Ask about people in their own request. RESEARCH_SPLIT_FOLLOWUP=false asks one
# combined question, as before.
SPLIT = os.environ.get("RESEARCH_SPLIT_FOLLOWUP", "true").lower() not in {"0", "false", "no"}
MAX_FIELDS = 16
_MAX_NAMES_TO_CONFIRM = 4
_NEVER_ANSWERED = frozenset({"not_searched", "not_returned"})
_ACCEPTED = {"accepted_and_mapped", "carried_forward"}
BLOCKED_SITE = frozenset({"challenged", "unreachable", "blocked_by_robots", "redirected_off_domain", "error"})

# The decision makers worth finding, and how their titles read. The first six
# are who a staffing conversation is with; the rest shape what is bought.
_ROLES = (
    ("CEO", ("ceo", "chief executive")),
    ("CTO or CIO", ("cto", "cio", "chief technology", "chief information officer", "technology officer")),
    ("CFO", ("cfo", "chief financial")),
    ("Chief People Officer or CHRO", ("chro", "chief people", "chief human", "head of people", "vp of people",
                                      "vp, people")),
    ("VP or Head of Engineering", ("vp of engineering", "vp engineering", "vp, engineering", "head of engineering",
                                   "svp engineering", "vice president of engineering")),
    ("Head of Talent Acquisition or Recruiting", ("talent", "recruiting", "recruitment")),
    ("Chief Information Security Officer or head of security", ("ciso", "information security", "head of security",
                                                                "chief security")),
    ("Chief Product Officer or head of product", ("chief product", "cpo", "head of product", "vp of product",
                                                  "vp product", "product and technology")),
    ("COO or President", ("coo", "chief operating", "president and")),
)
# Facts the website usually supplies, so a blocked one leaves them open.
_FROM_THE_SITE = ("description", "services", "headquarters", "employee_range", "hiring_service_fit",
                  "founded_year", "products", "customers")
# Otherwise, in the order a staffing pitch needs them: where it works, what it is hiring for and who owns it
# come before the finance details, so they fit within MAX_FIELDS.
_VALUABLE = ("headquarters", "operating_locations", "employee_range", "description", "services",
             "hiring_service_fit", "open_roles", "hiring_trends", "parent_company", "technology_stack",
             "stated_challenges", "initiatives", "recent_news", "customers", "founders")
# Then the rest, so nothing is dropped after one try. ``industry`` is left out:
# the unverified discovery value on it is what scoring reads.
_ALSO_ASK = ("products", "partnerships", "revenue", "arr", "total_funding", "funding_rounds", "investors",
             "valuation", "company_classification", "business_category", "official_website", "founded_year",
             "business_model", "target_customers", "target_industries", "subsidiaries")


def names_line(company: Any) -> str:
    names = recency.company_names(company)
    first = company.name or names[0]
    others = [n for n in names if n.casefold() != first.casefold() and n.casefold() != company.domain.split(".")[0]]
    return f'"{first}" ({company.domain})' + (
        f", also known as {', '.join(chr(34) + n + chr(34) for n in others)}" if others else "")


def _parent(company: Any) -> str:
    owner = recency.ownership(company)
    return owner["parent"] if owner else ""


_SEARCHES: dict[str, tuple[str, ...]] = {
    "identity": ("{n} headquarters", "{n} acquired by", "{n} formerly known as", "{n} parent company"),
    "financials": ("{n} funding round {y}", "{n} acquisition OR investment {y}", "{n} valuation {y}",
                   "{n} annual recurring revenue {y}"),
    "profile": ("{n} leadership team", "{n} appoints chief {y}", "{n} new CFO OR CTO {y}",
                "{n} Chief People Officer", "{n} VP Engineering", "{n} head of talent acquisition",
                "{n} careers hiring {y}", "{n} jobs apply online",
                "{n} careers oraclecloud OR myworkdayjobs OR greenhouse OR ashbyhq OR lever"),
    "gap_people": ("{n} announces appointment {y}", "{n} joins as chief {y}", "{n} promoted to chief {y}",
                   "{n} steps down OR departs {y}", "{n} head of engineering", "{n} head of security"),
    "market": ("{n} announces {y}", "{n} customer case study", "{n} partnership {y}", "{n} layoffs OR hiring {y}",
               "{n} CEO interview {y}", "{n} CTO podcast OR interview {y}", "{n} engineering blog",
               "{n} strategy priorities {y}"),
}
_STAGE_ADVICE = {
    "identity": "Take the headquarters from the company's own site or the dateline of its own recent press"
                " releases; directory listings are often out of date.",
    "profile": "For leadership, write one FINDINGS sentence for each person, giving the name, the exact title and,"
               " when the source states it, the month they were appointed. If a person starts on a later date,"
               " say so with that date; never list someone who has left. For open roles give job titles from the"
               " company's own careers page or job board, not department names or a job aggregator's counts."
               " Find the page where this company takes job applications. It is often on another system's domain"
               " (for example oraclecloud.com, myworkdayjobs.com, greenhouse.io, ashbyhq.com, lever.co or"
               " smartrecruiters.com). When you find it, give that page's own full address as"
               " open_roles_source_url; never write an address you did not find.",
    "market": "Take products and customers from sources published in the last two years. For stated challenges"
              " and initiatives read what the company and its leaders say themselves: executive interviews and"
              " podcasts, its blog and engineering posts, annual reports and its own job descriptions of what the"
              " new team will fix. Report only what is said, with who said it.",
    "financials": "Report the newest funding, investment or acquisition with its month and year, even when an older"
                  " round is better known. Name a round as the company announced it (Seed, Series B); never use a"
                  " database's label for a share filing. For a listed company report revenue from its latest filing"
                  " rather than private funding rounds.",
    "gap_people": "Write one FINDINGS sentence for each person, naming the company, the person and the exact title,"
                  " and cite the announcement or the company's own page. Give any start date still ahead.",
}


def search_rules(company: Any, stage: str, *, site_status: str = "", today: Optional[date] = None) -> str:
    """Search instructions specific to this company and this stage."""
    now = recency.today_date(today)
    name = company.name or company.domain.split(".")[0]
    names = recency.company_names(company)
    lines = [
        f"SEARCHING (today is {now.isoformat()}):",
        f"- The company is {names_line(company)}.",
        "- Every search query must contain the company name or domain. Never search a bare operator, a single"
        " generic word, or a topic without the company name.",
        f"- Prefer sources from the last 12 months; where two sources disagree, use the newer and give its date.",
        "- For headcount, revenue and recurring revenue report the newest figure you can find, with the month and"
        " year it refers to; do not report an older figure when a newer one exists.",
    ]
    if parent := _parent(company):
        lines.append(f"- It is owned by {parent}: use that to find news, but report facts about {name} itself,"
                     f" never {parent}'s headcount, revenue or executives.")
    queries = [q.format(n=f'"{name}"', y=now.year) for q in _SEARCHES.get(stage, ())]
    if len(names) > 1 and stage in _SEARCHES:
        newer = next((n for n in names if n.casefold() != name.casefold()
                      and n.casefold() != company.domain.split(".")[0]), "")
        if newer:
            queries.insert(0, f'"{newer}" "{name}" {now.year}')
    if queries:
        lines.append("- Searches worth running: " + "; ".join(queries))
    if advice := _STAGE_ADVICE.get(stage):
        lines.append(f"- {advice}")
    if site_status in BLOCKED_SITE:
        lines.append(
            f"- The company's own website could not be read. Look for the same facts in press releases"
            f" (businesswire.com, prnewswire.com, globenewswire.com), news reporting, regulatory filings, the"
            f" company's LinkedIn page and its job-board listings. Search '\"{name}\" press release {now.year}' and"
            f" '\"{name}\" announces'. A fact still needs a source that states it.")
    return "\n".join(lines)


@dataclass
class Plan:
    fields: tuple[str, ...] = ()
    questions: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.fields or self.questions)


def _unresolved(company: Any, name: str) -> bool:
    outcome = company.research_outcomes.get(name)
    status = outcome.get("status") if isinstance(outcome, dict) else None
    return status not in _ACCEPTED and status != research_fields.NOT_APPLICABLE


def _never_answered(company: Any) -> tuple[str, ...]:
    """Fields whose stage ran and gave no answer at all. Leaders have their own follow-up."""
    outcomes = company.research_outcomes
    if not outcomes.get("_metrics"):
        return ()
    names = dict.fromkeys((*_VALUABLE, *_ALSO_ASK, "funding", *research_fields.DEPTH_FIELD_NAMES))
    return tuple(
        name for name in names
        if not isinstance(outcomes.get(name), dict) or outcomes[name].get("status") in _NEVER_ANSWERED
    )


def _held_titles(company: Any) -> list[str]:
    return [str(recency._claim_of(i).get("title") or "").casefold() for i in recency.leaders(company)]


def plan(
    company: Any, *, site_status: str = "", today: Optional[date] = None, part: Optional[str] = None,
) -> Plan:
    """What a follow-up should ask about this company.

    ``part`` is ``"people"``, ``"business"`` or None for both in one question.
    """
    people, business = part in (None, "people"), part in (None, "business")
    now = recency.today_date(today)
    since = (now - timedelta(days=recency.RECENT_DAYS)).strftime("%B %Y")
    who = company.name or company.domain.split(".")[0]
    result = Plan()

    def ask(topic: str, question: str) -> None:
        result.topics.append(topic)
        result.questions.append(question)

    # 1. Who runs it now.
    titles = _held_titles(company)
    missing = [role for role, words in _ROLES if not any(w in t for t in titles for w in words)]
    if missing and people:
        ask("missing_roles", f"Who currently holds these roles at {who}: {', '.join(missing)}? Search each role by"
                             f" name. Report each person found as an \"executive\" change.")
    outcome = company.research_outcomes.get("leadership")
    outcome = outcome if isinstance(outcome, dict) else {}
    for conflict in (outcome.get("office_conflicts") or [])[:2] if people else ():
        ask("office_conflict", f"Sources name different people as {conflict['office']} of {who}:"
                               f" {' and '.join(conflict['people'])}. Who holds it now, and since when?")
    waiting = [recency._claim_of(i) for i in outcome.get("unconfirmed_people") or []][:_MAX_NAMES_TO_CONFIRM]
    if waiting and people:
        listed = "; ".join(f"{p.get('name')} ({p.get('title')})" for p in waiting)
        ask("unconfirmed_people", f"Are these people still in these roles at {who}: {listed}? Report an"
                                  f" \"executive\" change for each who is, a \"departure\" for each who has left.")
    if people:
        ask("leadership_changes", f"Which executives joined or left {who} since {since}? Report each as an"
                                  f" \"executive\" or \"departure\" change with its date.")
    if not business:
        return result

    # 2. Who owns it, and the newest money event.
    ask("ownership", f"Has {who} been acquired, merged, renamed or taken a significant investment since"
                     f" {(now - timedelta(days=3 * 365)).year}? Who owns it today? Report \"acquisition\" (name the"
                     f" acquirer), \"investment\" or \"rename\" changes with dates.")
    events = recency.funding_events(company, today)
    newest = date.fromisoformat(events[0]["date"]) if events else None
    kind = str(getattr(getattr(company, "company_type", None), "value", "") or "")
    if "public" not in kind.lower() and not recency.is_recent(newest, today):
        known = f"the newest we have is from {newest.year}" if newest else "we have none dated"
        ask("funding", f"What is the most recent funding round, investment or valuation of {who}? ({known}.)"
                       f" Report it as a \"funding\" change with amount and date.")

    # 3. Hiring pressure.
    ask("hiring", f"Has {who} announced layoffs, a hiring freeze or a major hiring plan since {since}?"
                  f" Report \"layoffs\" or \"hiring\" changes with dates.")

    # 4. Facts still missing.
    blocked = site_status in BLOCKED_SITE
    order = tuple(dict.fromkeys((
        *_never_answered(company), *(_FROM_THE_SITE if blocked else ()), *_VALUABLE, *_ALSO_ASK)))
    result.fields = tuple(name for name in order if _unresolved(company, name))[:MAX_FIELDS]
    if result.fields:
        result.topics.append("missing_fields" + ("_site_blocked" if blocked else ""))
    return result


_CHANGES_SCHEMA = """    "recent_changes": [
      {"type": "executive|departure|acquisition|investment|funding|rename|layoffs|hiring",
       "statement": "one sentence from the source, naming the company",
       "date": "YYYY-MM or YYYY-MM-DD (null only for a current executive whose start date is not stated)",
       "person": "for executive and departure", "role": "for executive and departure",
       "acquirer": "for acquisition", "investor": "for investment", "amount": "for funding and investment",
       "new_name": "for rename", "source_url": "exact supporting URL"}
    ]"""


def changes_schema() -> str:
    return _CHANGES_SCHEMA


def question_block(company: Any, chosen: Plan) -> str:
    """The follow-up's own instructions, placed above the known facts."""
    questions = [f"{n}. {q}" for n, q in enumerate(chosen.questions, 1)]
    who = company.name or company.domain.split(".")[0]
    missing = [f"- {research_fields.question_for(f).replace('this company', who).replace('the company', who)}"
               for f in chosen.fields]
    text = (
        "FOLLOW-UP INVESTIGATION. Earlier research left the points below open. For each, run its own search."
        " Answer in FINDINGS first, one sentence per fact with its source URL, then in the JSON.\n"
        "Recent changes (return them in \"recent_changes\"; omit anything no source states):\n"
        + "\n".join(questions))
    if missing:
        text += "\nFields still missing (return them under their own keys):\n" + "\n".join(missing)
    return text + "\n"


def record(
    company: Any, chosen: Plan, *, completed: bool, run_id: Optional[str] = None, key: str = KEY,
) -> None:
    company.research_outcomes[key] = {
        "topics": chosen.topics, "fields": list(chosen.fields), "questions": len(chosen.questions),
        "completed": completed, "changes_held": len(recency.changes(company)), "run_id": run_id,
    }
