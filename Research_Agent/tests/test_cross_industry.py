"""The whole pipeline, end to end, on very different kinds of organisation. All offline.

Replies are shaped like the provider's (prose findings, JSON, grounding segments)
and carry the awkward cases real replies do: a title spelled two ways, a
nickname, a very long link, and an appointment that has not started.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta

import pytest

from csg import coverage, dossier, recency
from csg.discovery import reply_journal, research
from csg.models import Company

ORGANISATIONS = [
    # name, domain, industry word, chief's name, short title, spelled-out title
    ("Riverbend Clinics", "riverbendclinics.example", "healthcare", "Amara Diallo", "Co-CEO",
     "Co-Chief Executive Officer"),
    ("Hollis & Vane", "hollisvane.example", "retail", "Tomas Vega", "CEO & Co-Founder",
     "co-founder and chief executive officer"),
    ("Ferro Castings", "ferrocastings.example", "manufacturing", "Ingrid Solheim", "SVP, Operations",
     "Senior Vice President, Operations"),
    ("Lumen Advisory", "lumenadvisory.example.co.uk", "consulting", "Priya Nair", "VP of Engineering",
     "Vice President of Engineering"),
    ("Open Shelter Trust", "openshelter.example.org", "nonprofit", "Samuel Adeyemi", "CFO",
     "Chief Financial Officer"),
]


def response(findings: list[tuple[str, str]], data: dict) -> dict:
    """A provider response: each (sentence, url) is a finding that grounding supports."""
    prose = "FINDINGS\n" + "\n".join(f"{sentence} ({url})." for sentence, url in findings)
    urls = list(dict.fromkeys(url for _sentence, url in findings))
    return {"candidates": [{
        "content": {"role": "model", "parts": [{"text": prose + "\n" + json.dumps(data)}]},
        "finish_reason": "STOP",
        "grounding_metadata": {
            "grounding_chunks": [{"web": {"uri": url, "title": "source"}} for url in urls],
            "grounding_supports": [{"grounding_chunk_indices": [urls.index(url)], "segment": {"text": sentence}}
                                   for sentence, url in findings],
            "web_search_queries": ["query"],
        }}]}


class Replies:
    def __init__(self, by_stage):
        self.by_stage, self.asked = by_stage, []

    def take(self, stage, prompt):
        from google.genai import types

        self.asked.append(stage)
        return types.GenerateContentResponse.model_validate(self.by_stage.get(stage) or response([], {}))

    def keep(self, *args):
        pass

    def settle(self, stage):
        pass


@pytest.fixture(autouse=True)
def _pipeline(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(coverage, "ENABLED", True)
    monkeypatch.setattr(coverage, "SPLIT", True)
    monkeypatch.setattr(research, "_EMPTY_GROUNDING_RETRIES", 0)   # this test counts each request


def research_one(name, domain, industry, chief, short, spelled):
    site = f"https://{domain}/leadership"
    starts = (date.today() + timedelta(days=45)).strftime("%B %d, %Y")
    newcomer_page = f"https://www.prnewswire.com/news-releases/{'x' * 340}.html"
    first = chief.split()[0]
    nicknamed = chief.replace(" ", ' "Sam" ', 1)
    profile = response(
        [(f"{nicknamed} is the {spelled} of {name}", site),
         (f"Noor Haddad is the Chief People Officer of {name}", site)],
        {"leadership": [{"name": chief, "title": short, "source_url": site, "excerpt": f"{first} leads"},
                        {"name": "Noor Haddad", "title": "Chief People Officer", "source_url": site,
                         "excerpt": "Noor"}]},
    )
    arrival = f"Jo Lindqvist will join {name} as Chief Technology Officer effective {starts}"
    people = response(
        [(arrival, newcomer_page)],
        {"recent_changes": [{"type": "executive", "person": "Jo Lindqvist", "role": "Chief Technology Officer",
                             "date": date.today().strftime("%Y-%m"), "statement": f"{arrival}.",
                             "source_url": newcomer_page}]},
    )
    replies = Replies({"profile": profile, "gap_people": people})
    company = Company(domain=domain, name=name, industry=industry)
    with reply_journal.use(replies):
        asyncio.run(research.enrich_company_firmographics(company))
    return company, replies, newcomer_page


@pytest.mark.parametrize("organisation", ORGANISATIONS, ids=[o[2] for o in ORGANISATIONS])
def test_the_pipeline_keeps_what_it_finds(organisation):
    name, _domain, _industry, chief, _short, _spelled = organisation
    company, replies, long_link = research_one(*organisation)

    assert replies.asked == ["identity", "financials", "profile", "market", "gap_people", "gap_fill"]
    listed = {p["name"]: p for p in dossier._people(company)}
    assert chief in listed, "a title spelled two ways is one claim"
    assert "Noor Haddad" in listed
    assert any(c["source_url"] == long_link for c in recency.changes(company)), "the long link is kept whole"
    assert listed["Jo Lindqvist"]["status"] == "incoming", "not current until the start date"


@pytest.mark.parametrize("organisation", ORGANISATIONS[:2], ids=["healthcare", "retail"])
def test_a_company_with_nothing_published_gets_no_invented_facts(organisation):
    name, domain, industry, *_ = organisation
    company = Company(domain=domain, name=name, industry=industry)
    with reply_journal.use(Replies({})):
        asyncio.run(research.enrich_company_firmographics(company))
    assert dossier._people(company) == []
    assert recency.changes(company) == []
    assert company.revenue is None and company.funding is None
