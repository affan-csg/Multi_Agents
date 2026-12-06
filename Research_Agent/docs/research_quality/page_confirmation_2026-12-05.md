# Page confirmation of high-value claims

Date: 2026-12-05. Uncommitted and undeployed. No Gemini or Hunter call, no
database read or write: the measurement used the local Phase 0 export and
public pages only.

**Partly superseded** the same day by
[freshness_postings_handoff_2026-12-05.md](freshness_postings_handoff_2026-12-05.md):
old and undated evidence no longer confirms present claims, the posting rule is
stricter, and held companies' contacts are withheld.

## What it does

After job discovery and before the research is saved and scored, each cited
page behind a high-value claim is fetched and read (`csg/page_confirmation.py`,
rules in `csg/claim_matching.py`). Order: leadership and founders; website,
legal name, headquarters, parent; funding and revenue; employee count; open
roles and hiring; technology. It only annotates evidence. It never changes a
stored value or field status and never accepts a rejected claim.

Each checked evidence item gets `page_check`: source URL, final URL after
redirects, HTTP status, publisher tier, result, reason, and one result per
claimed value. `research_outcomes._page_confirmation` holds the counts.

## Claim grades

| Grade | Meaning |
|---|---|
| page_confirmed | the page (tier 3 or better) states the claim about this company, or the employer's own current postings do |
| corroborated | not page-confirmed; 2+ independent publishers state it and their pages do not refute it |
| grounded_only | only provider grounding: page unread, ambiguous, or low-authority |
| unsupported | the page was read and does not state it, or is about something else |
| contradicted | an authoritative page states something that conflicts with it |

Loading a page proves nothing. A role must sit with its person, an amount with
its round, a headcount with a headcount word, a technology with a usage or
requirement statement. Unread (error, robots, bot challenge, non-HTML,
timeout), thin, script-rendered and truncated pages refute nothing. A page from
an unclassified publisher can neither confirm nor contradict.

## Effect on field grades and the gate

Thresholds are unchanged: core coverage 0.75, supported share 0.40.

- A field is page-confirmed only if every value it stands for is.
- Unsupported or contradicted fields leave core coverage and supported share.
- A list with some unsupported values (`partly_unsupported`) is not supported.
- New hold reason `research_contradicted_by_source`.
- Refuted claims are not "verified" in the assessment and are not cited to
  qualification.

## Requests

Each URL once per run, robots.txt once per host, 24 pages and 60 s per
company, 15 s per page, through the guarded public-address-only fetcher.
Definitive checks are reused for 7 days, unread ones retried after 1 day.
Config switch: `page_confirmation: {enabled: false}`.

## Measured on the 10 scored companies

93 pages; 4 to 20 s per company; no company hit the page budget.

Claim values: 114 page-confirmed (64 from pages, 50 from current postings),
0 corroborated, 140 grounded-only, 12 unsupported, 1 contradicted. Check
results behind grounded-only: 77 unread (mostly HTTP 403/429, bot challenges
and robots), 44 stated only by unclassified publishers, 19 undecidable.

| Company | Supported share | Core facts | Gate with fresh jobs, after |
|---|---|---|---|
| abnormalsecurity.com | 7% -> 36% | 11 -> 10 of 12 | evidence weak |
| anyscale.com | 39% -> 46% | 11 -> 11 | menu text stored (evidence reason cleared) |
| axonius.com | 36% -> 36% | 5 -> 5 | coverage low, evidence weak |
| dataiku.com | 27% -> 32% | 7 -> 7 | coverage low, evidence weak |
| datarobot.com | 23% -> 23% | 11 -> 10 | evidence weak, menu text |
| huggingface.co | 7% -> 14% | 8 -> 8 | coverage low, evidence weak |
| scale.com | 33% -> 36% | 11 -> 10 | evidence weak, contradicted leadership, menu text |
| starburst.io | 46% -> 50% | 10 -> 10 | menu text |
| vanta.com | 44% -> 48% | 10 -> 10 | passes |
| wandb.ai | 39% -> 39% | 10 -> 9 | evidence weak |

Pass count is 1 of 10 before and after.

## Scores

Page confirmation changes no score: scoring does not read evidence grades.
"Production" is the stored score (old rules, old postings). The other columns
are computed in memory.

| Company | Production | New rules, stored postings | New rules, fresh jobs (before and after confirmation) | Fresh jobs, 45-day rule |
|---|---|---|---|---|
| abnormalsecurity.com | 0.0 D | 0.0 D (disqualified) | 71.0 A | 64.2 B |
| anyscale.com | 53.2 B | 73.5 A | 73.5 A | 51.0 B |
| axonius.com | 0.0 D | 0.0 D (disqualified) | 65.8 B | 49.7 C |
| dataiku.com | 47.8 C | 57.8 B | 57.8 B | 44.6 C |
| datarobot.com | 21.0 D | 21.0 D | 25.5 D | 25.5 D |
| huggingface.co | 43.1 C | 69.8 B | 69.8 B | 49.4 C |
| scale.com | 20.1 D | 20.1 D | 78.8 A | 58.6 B |
| starburst.io | 52.6 B | 60.5 B | 61.1 B | 48.0 C |
| vanta.com | 69.5 B | 75.3 A | 75.3 A | 64.6 B |
| wandb.ai | 18.2 D | 18.2 D | 18.2 D | 18.2 D |

Tiers A/B/C/D: production 0/3/2/5; stored postings 2/3/0/5; fresh jobs 4/4/0/2;
fresh jobs under the 45-day rule 0/4/4/2. An earlier note gave fresh jobs as
3/5/0/2: that run skipped the pipeline's practice-area classification.

## The 14-day posting rule

A posting is current if its ownership and live listing were verified and it is
not closed, and either it is at most 45 days old (by posting date, else first
seen), or the employer's own ATS board listed it within the last 14 days. The
second clause applies to ATS boards only, not careers-page links. A posting
missing from a complete board listing (Greenhouse, Ashby, Lever, Workable)
loses confirmation. Without a rescan the board clause lapses after 14 days and
the 45-day rule applies again.

| Company | Found | Current with the rule | Under 45-day rule | 15 days on, no rescan |
|---|---|---|---|---|
| abnormalsecurity.com | 84 | 84 | 44 | 26 |
| anyscale.com | 24 | 24 | 8 | 5 |
| axonius.com | 19 | 19 | 8 | 5 |
| dataiku.com | 17 | 17 | 9 | 7 |
| datarobot.com | 0 | 0 | 0 | 0 |
| huggingface.co | 9 | 9 | 4 | 4 |
| scale.com | 160 | 160 | 37 | 27 |
| starburst.io | 34 | 34 | 11 | 5 |
| vanta.com | 56 | 56 | 28 | 15 |
| wandb.ai | 0 | 0 | 0 | 0 |
| total | 403 | 403 | 149 | 94 |

A score keeps the counts it was computed with until the company is rescored.

## `require_contact_email: false`

Reproduced with Outreach's real import code and invented data: Research
answered `outreach_ready: false`, Outreach still imported the company, and the
imported record carried the contact's address, which is all campaign creation
checks. With the default `true` it is excluded. Outreach is unchanged.

Research-side protection that does not rely on Outreach (**not implemented**):
`company_detail` withholds `contacts` whenever the readiness decision fails, as
it already does when score lineage is missing, unless the request asks for
review access, which only the Dashboard would send. Held companies then arrive
without an address and cannot enter a campaign under either setting. It does
not retract contacts Outreach already cached, and the Dashboard needs the
matching change.

## Limits

- Pages that block automated reading stay grounded-only.
- Confirmation means the page says it, not that it is still true: a 2023
  article confirmed a 170-person headcount. Page dates are not weighed.
- Rules are deterministic English text matching. Hand audits of the live run
  found false results (name/title cards, markup attributes, fact panels, a
  superseded interim title) that are fixed and tested; others may remain.
- Description, services, industry and classification claims are not checked.
- Companies already stored gain checks only when processed again.
- Re-research from the CLI runs the checks; a manual rescore does not.
