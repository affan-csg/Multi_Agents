"""Readers for three job-board vendors the GA and Midwest tests found unsupported: Gem, JazzHR and TriNet Hire.

Every response here is a fixture (``tests/fixtures/ats/README.md`` says where each came from) or a variation of
one. None was read from a board of a company Research is checking, so these tests show that the readers handle the
documented shapes, not that any particular company's board works.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from csg import ats
from csg.ats import diagnostics, gem, jazzhr, trinet
from csg.ats._common import Listing
from csg.job_display import provider_name
from jobweb import Web

FIXTURES = Path(__file__).parent / "fixtures" / "ats"
GEM_POSTS = json.loads((FIXTURES / "gem_job_posts.json").read_text())
JAZZ_FEED = (FIXTURES / "jazzhr_feed.xml").read_text()
TRINET_BOARD = (FIXTURES / "trinet_board.html").read_text()

GEM_API = "https://api.gem.com/job_board/v0/acme/job_posts/"
JAZZ_API = "https://app.jazz.co/feeds/export/jobs/acme"
TRINET_TOKEN = "1-trinet-cloud"
TRINET_URL = "https://app.trinethire.com/companies/1-trinet-cloud/jobs"


def run(coro):
    return asyncio.run(coro)


def fetch(adapter, web, token, domain="acme.com"):
    return run(adapter.fetch(web, domain, token))


def checked(adapter, provider, web, token, domain="acme.com"):
    """The read as job discovery makes it: through the recorder that marks refused or down boards as unread."""
    async def go():
        with diagnostics.recording() as log:
            postings = await diagnostics.checked_fetch(web, adapter, provider, domain, token)
        return postings, log
    return run(go())


# --- registration ---------------------------------------------------------------------------------

@pytest.mark.parametrize("provider,name", [("gem", "Gem"), ("jazzhr", "JazzHR"), ("trinet", "TriNet Hire")])
def test_each_new_reader_is_registered_with_link_patterns_and_a_display_name(provider, name):
    assert provider in ats.ADAPTERS and ats.BOARD_LINK_PATTERNS[provider]
    assert provider_name(provider) == name


@pytest.mark.parametrize("provider", ["gem", "jazzhr", "trinet"])
def test_no_new_reader_is_ever_guessed(provider):
    # Each board name is one a company chose (TriNet's even starts with an internal number): read only from a link.
    assert provider not in ats.PROBEABLE_PROVIDERS


# --- Gem ------------------------------------------------------------------------------------------

def test_gem_reads_the_documented_job_posts_list():
    web = Web(jsons={GEM_API: (200, GEM_POSTS)})
    assert run(gem.verify(web, "acme"))
    postings = fetch(gem, web, "acme")
    assert isinstance(postings, Listing) and postings.complete and not postings.unreadable
    (job,) = postings
    assert job.ats_provider == "gem" and job.external_id == "am9icG9zdDoxt66pB6mvVDH0kCIS4bLF"
    assert job.title == "Engineering Manager (AI Products)"
    assert job.location == "San Francisco, United States"
    assert job.department == "Engineering" and job.employment_type == "Full-time"
    assert job.url == "https://jobs.gem.com/gem/am9icG9zdDoxt66pB6mvVDH0kCIS4bLF"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert postings.url == "https://jobs.gem.com/acme"


def test_gem_falls_back_to_offices_and_marks_remote_roles():
    post = copy.deepcopy(GEM_POSTS[0])
    post.update(id="p2", location=None, location_type="remote",
                offices=[{"name": "NYC", "location": {"name": "New York, United States"}}],
                departments=[{"name": "Engineering"}, {"name": "Platform"}], employment_type="contract")
    (job,) = fetch(gem, Web(jsons={GEM_API: (200, [post])}), "acme")
    assert job.location == "Remote - New York, United States"
    assert job.department == "Engineering, Platform" and job.employment_type == "Contract"


def test_gem_skips_posts_without_an_id_or_title_and_reports_what_it_could_not_list():
    broken = [{"title": "No id"}, {"id": "x"}, "not a post", GEM_POSTS[0]]
    postings = fetch(gem, Web(jsons={GEM_API: (200, broken)}), "acme")
    assert len(postings) == 1 and postings.reported_total == 4 and not postings.complete


def test_gem_empty_board_is_an_empty_board():
    postings = fetch(gem, Web(jsons={GEM_API: (200, [])}), "acme")
    assert postings == [] and not postings.unreadable and run(gem.verify(Web(jsons={GEM_API: (200, [])}), "acme"))


def test_gem_unknown_board_is_not_a_board():
    # Gem answers an unknown vanity path with 404 and a JSON error.
    web = Web(jsons={GEM_API: (404, {"error": "Job board with vanity URL path acme not found"})})
    assert not run(gem.verify(web, "acme"))


@pytest.mark.parametrize("body", [{"jobs": []}, "<html>Just a moment...</html>", None])
def test_gem_malformed_answer_is_an_extraction_failure_not_an_empty_board(body):
    web = Web(jsons={GEM_API: (200, body)})
    assert not run(gem.verify(web, "acme"))
    postings = fetch(gem, web, "acme")
    assert postings == [] and postings.unreadable and postings.malformed


@pytest.mark.parametrize("status", [403, 429, 503])
def test_gem_refused_or_throttled_read_is_unreadable(status):
    postings, log = checked(gem, "gem", Web(jsons={GEM_API: (status, None)}), "acme")
    assert postings == [] and postings.unreadable and not getattr(postings, "malformed", False)
    assert log.attempts[-1]["result"] == diagnostics.UNREACHABLE


@pytest.mark.parametrize("link,token", [
    ("https://jobs.gem.com/acme", "acme"),
    ("https://jobs.gem.com/acme-labs/am9icG9zdDox", "acme-labs"),
    ("https://api.gem.com/job_board/v0/acme_co/job_posts/", "acme_co"),
])
def test_gem_board_addresses_name_the_board(link, token):
    assert ("gem", token) in ats.board_links(f'<a href="{link}">Jobs</a>')


def test_a_gem_lookalike_host_is_not_gem():
    assert not any(p.search("https://notjobs.gem.com/acme") for p in gem.LINK_PATTERNS[:1])


# --- JazzHR ---------------------------------------------------------------------------------------

def test_jazzhr_reads_the_documented_feed():
    web = Web(pages={JAZZ_API: (200, JAZZ_FEED)})
    assert run(jazzhr.verify(web, "acme"))
    postings = fetch(jazzhr, web, "acme")
    (job,) = postings
    assert job.ats_provider == "jazzhr" and job.external_id == "job_20170224230626_FPYZRT7IELMUEIX3"
    assert job.title == "Software Engineer" and job.department == "Engineering"
    assert job.location == "Seattle, WA, United States" and job.employment_type == "Full Time"
    assert job.url == "http://myjazzhrsubdomain.applytojob.com/apply/yvcLOyyQsD/Software-Engineer"
    assert "Build and ship software." in job.description
    assert postings.complete and postings.url == "https://acme.applytojob.com/apply"


def _feed(*jobs: str) -> str:
    return "<?xml version='1.0' encoding='UTF-8'?><jobs><company>Acme</company>" + "".join(jobs) + "</jobs>"


def _job(ident: str, title: str, status: str = "Open", url: str = "https://acme.applytojob.com/apply/x/y") -> str:
    return (f"<job><id>{ident}</id><status>{status}</status><title>{title}</title><url>{url}</url>"
            "<city>Remote</city></job>")


def test_jazzhr_keeps_only_open_jobs_and_safe_links():
    body = _feed(_job("1", "Open role"), _job("2", "Closed role", status="Closed"),
                 _job("3", "Odd link", url="javascript:alert(1)"))
    postings = fetch(jazzhr, Web(pages={JAZZ_API: (200, body)}), "acme")
    assert [p.title for p in postings] == ["Open role", "Odd link"]
    assert postings[1].url is None and postings.reported_total == 2


def test_jazzhr_empty_feed_is_an_empty_board():
    postings = fetch(jazzhr, Web(pages={JAZZ_API: (200, _feed())}), "acme")
    assert postings == [] and not postings.unreadable


@pytest.mark.parametrize("status", [404, 410])
def test_jazzhr_missing_or_inactive_account_is_not_a_board(status):
    # Checked against JazzHR: an unknown subdomain answers 404, an inactive career page 410.
    assert not run(jazzhr.verify(Web(pages={JAZZ_API: (status, "")}), "acme"))


@pytest.mark.parametrize("body", [
    "<html><body>Inactive Career Page</body></html>",
    "<jobs><job><id>1</id>",                                                     # cut off
    "<rss><channel/></rss>",                                                     # some other feed
    "<?xml version='1.0'?><!DOCTYPE jobs [<!ENTITY x 'y'>]><jobs>&x;</jobs>",   # declares entities
])
def test_jazzhr_malformed_feed_is_an_extraction_failure(body):
    web = Web(pages={JAZZ_API: (200, body)})
    assert not run(jazzhr.verify(web, "acme"))
    postings = fetch(jazzhr, web, "acme")
    assert postings == [] and postings.malformed and postings.unreadable


def test_jazzhr_rate_limit_is_unreadable_never_empty():
    # JazzHR documents the feed as heavily rate limited.
    postings, log = checked(jazzhr, "jazzhr", Web(pages={JAZZ_API: (429, "")}), "acme")
    assert postings == [] and postings.unreadable and log.attempts[-1]["result"] == diagnostics.UNREACHABLE


@pytest.mark.parametrize("link,token", [
    ("https://acme.applytojob.com/apply", "acme"),
    ("https://acme-labs.applytojob.com/apply/yvcLOyyQsD/Software-Engineer", "acme-labs"),
    ("https://app.jazz.co/widgets/buttons/create/acme", "acme"),
    ("https://app.jazz.co/feeds/export/jobs/acme", "acme"),
])
def test_jazzhr_board_addresses_name_the_board(link, token):
    assert ("jazzhr", token) in ats.board_links(f'<a href="{link}">Jobs</a>')


@pytest.mark.parametrize("token", sorted(jazzhr.NOT_A_BOARD))
def test_jazzhrs_own_hosts_are_never_a_customer_board(token):
    web = Web(pages={f"https://app.jazz.co/feeds/export/jobs/{token}": (200, JAZZ_FEED)})
    assert not run(jazzhr.verify(web, token))


# --- TriNet Hire ----------------------------------------------------------------------------------

def test_trinet_reads_the_board_table():
    web = Web(pages={TRINET_URL: (200, TRINET_BOARD)})
    assert run(trinet.verify(web, TRINET_TOKEN))
    postings = fetch(trinet, web, TRINET_TOKEN, domain="trinet.com")
    assert [(p.external_id, p.title, p.employment_type, p.location) for p in postings] == [
        ("9866", "Dev Ops Engineer, Infrastructure", "Full-time", "TriNet - Austin, TX"),
        ("10598", "Senior Product Manager (Perform and Learn)", "Full-time", "triNet - Dublin"),
    ]
    assert postings[0].url == f"{TRINET_URL}/9866-dev-ops-engineer-infrastructure"
    assert all(p.department is None and p.ats_provider == "trinet" for p in postings)   # the page shows none


def test_trinet_rows_that_link_another_companys_jobs_are_not_read():
    # The same table, asked for under another company's id: its job links are not this board's.
    other = "https://app.trinethire.com/companies/2-acme/jobs"
    postings = fetch(trinet, Web(pages={other: (200, TRINET_BOARD)}), "2-acme")
    assert postings == [] and not postings.unreadable


def test_trinet_follows_the_pages_own_next_link_and_nothing_else():
    first = TRINET_BOARD.replace("</table>", f'</table><a rel="next" href="{TRINET_URL}?page=2">Next</a>'
                                             '<a rel="next" href="https://evil.example/companies/1-trinet-cloud/jobs">x</a>')
    row = ('<tr class="job"><td><a href="/companies/1-trinet-cloud/jobs/12000-data-engineer">Data Engineer</a></td>'
           '<td class="type">Contract</td><td class="location">Remote</td></tr>')
    second = TRINET_BOARD.replace('<tbody class="sortable">', '<tbody class="sortable">' + row)
    web = Web(pages={TRINET_URL: (200, first), f"{TRINET_URL}?page=2": (200, second)})
    postings = fetch(trinet, web, TRINET_TOKEN, domain="trinet.com")
    assert [p.external_id for p in postings] == ["9866", "10598", "12000"]      # repeated rows counted once
    assert postings[2].url.startswith("https://app.trinethire.com/companies/1-trinet-cloud/jobs/12000")
    assert not any("evil.example" in u for u in web.requested)


def test_trinet_pagination_stops_at_its_limit_even_if_pages_keep_pointing_on():
    pages = {}
    for n in range(1, 15):
        url = TRINET_URL if n == 1 else f"{TRINET_URL}?page={n}"
        pages[url] = (200, TRINET_BOARD.replace("</table>", f'</table><a rel="next" href="{TRINET_URL}?page={n + 1}">n</a>'))
    web = Web(pages=pages)
    fetch(trinet, web, TRINET_TOKEN, domain="trinet.com")
    assert len(web.requested) == trinet.MAX_PAGES


def test_trinet_empty_board_is_an_empty_board():
    empty = TRINET_BOARD.split('<tbody class="sortable">')[0] + '<tbody class="sortable"></tbody></table></div>'
    postings = fetch(trinet, Web(pages={TRINET_URL: (200, empty)}), TRINET_TOKEN)
    assert postings == [] and not postings.unreadable


def test_trinet_challenge_page_is_an_extraction_failure_not_an_empty_board():
    challenge = "<html><title>Just a moment...</title><body>Checking your browser</body></html>"
    web = Web(pages={TRINET_URL: (200, challenge)})
    assert not run(trinet.verify(web, TRINET_TOKEN))
    postings = fetch(trinet, web, TRINET_TOKEN)
    assert postings == [] and postings.malformed and postings.unreadable


@pytest.mark.parametrize("status", [403, 429])
def test_trinet_refusal_is_unreadable(status):
    postings, log = checked(trinet, "trinet", Web(pages={TRINET_URL: (status, "")}), TRINET_TOKEN)
    assert postings == [] and postings.unreadable and log.attempts[-1]["result"] == diagnostics.UNREACHABLE


def test_trinet_unknown_company_is_not_a_board():
    assert not run(trinet.verify(Web(), "999999-nobody"))


@pytest.mark.parametrize("token", ["trinet-cloud", "1-", "abc-def", "1/../2-x"])
def test_trinet_needs_the_company_number_and_slug(token):
    web = Web(default=(200, TRINET_BOARD))
    assert not run(trinet.verify(web, token)) and web.requested == []


@pytest.mark.parametrize("link,token", [
    ("https://app.trinethire.com/companies/1-trinet-cloud/jobs", "1-trinet-cloud"),
    ("https://app.trinethire.com/companies/1-trinet-cloud/jobs/9866-dev-ops-engineer", "1-trinet-cloud"),
    ('<a href="https://app.trinethire.com/companies/42-acme">', "42-acme"),
])
def test_trinet_board_addresses_name_the_board(link, token):
    assert ("trinet", token) in ats.board_links(link)
    assert trinet.slug(token) == token.split("-", 1)[1]


def test_trinets_script_address_names_no_board():
    assert not trinet.LINK_PATTERNS[0].search("https://app.trinethire.com/embed.js")
