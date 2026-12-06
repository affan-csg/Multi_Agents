# Research quality fixes: what changed and what was measured

Date: 2026-12-05. Uncommitted and undeployed. No Gemini or Hunter call was made.

## Changes

| Area | Change | Code |
|---|---|---|
| Job links | only URLs identifying one job; "open roles" pages followed one level; a linked job counts only after its own page confirms it; menu labels rejected | `job_links.py`, `jobs_discovery.py` |
| Boards | a guessed empty board confirms nothing; a guessed board with openings beats an empty one; a Greenhouse board naming another employer is rejected; an ATS board linked from job pages is used | `ats/__init__.py` |
| Rebrands | a home-page redirect to a continuing brand name counts as the company's site (job discovery and board detection only) | `aliases.py` |
| Age (1d) | a posting the ATS board listed in the last 14 days is current whatever its age; others keep 45 days; postings missing from a full listing lose confirmation | `posting_validation.py`, `db.py` |
| Practice areas (1e) | title and department only; broken cloud pattern fixed | `scoring.py`, `config/icp.yaml` |
| Signals (1f) | urgency, contract and growth ignore benefits and EEO text | `text_signals.py` |
| Site crawl | menus, footers and sidebars are not services, customers or people; a grounding rejection is never overridden (the site wording is kept as `site_candidate`) | `discovery/site_profile.py` |
| Evidence | the research summary separates strong from weak verified fields, flags a parent company, keeps the stated employee range | `evidence_strength.py`, `discovery/research.py` |
| Gemini first attempt | profile stage asks for buying roles by name; ownership, technology and hiring search rules; the single gap call asks leadership, parent, hiring and technology first; same number of calls; request version `2026-12-role-targeted-v4` | `discovery/research.py`, `research_fields.py` |
| Hiring and technology | counted from current postings, with example URLs, no provider call | `job_intelligence.py` |
| Contacts and assessment | persona matches whole words; a contact named by public leadership evidence is linked to it | `research_assessment_generation.py` |
| Qualification input | may cite strongly evidenced research and posting facts | `handoff.py`, `prompts/qualify.md` |
| Safety gate | automatic qualification and `outreach_ready` need adequate evidence and no job-data conflict; readiness also needs a score and qualification in that run | `handoff.py` |
| Dashboard | reasons a company is not ready; withheld contacts explained; held and unrecorded companies in the run summary | `HandoffStatus.tsx` |

Gate thresholds are the approved "usable with review" ones: core coverage 0.75,
supported share 0.40, no menu text stored as facts. Scoring weights, tier
thresholds and qualification criteria are otherwise unchanged.

## Measured: job discovery on public career sites

Old committed code and new code, same day, same companies. SailPoint is
excluded: its Workday listing returned 0, 20 and 113 jobs on repeated runs of
the same adapter, so the difference is not attributable.

| 18 companies | Old | New, 45-day rule | New, with 1d |
|---|---|---|---|
| current postings | 217 | 308 | 689 |
| reported "none" (no openings) | 3 | 0 | 0 |
| reported "confirmed" | 12 | 14 | 14 |

Scale 0 to 160 (the old code chose an empty guessed board), Abnormal 2 menu
labels to 84 jobs (rebrand and linked Ashby board), Axonius 1 to 19.

## Measured: score impact on the 10 scored companies (nothing written)

| Tier count | A | B | C | D |
|---|---|---|---|---|
| stored postings, old rules | 0 | 3 | 2 | 5 |
| stored postings, new rules | 2 | 3 | 0 | 5 |
| fresh discovery, new rules | 3 | 5 | 0 | 2 |

Vanta urgency hits fall from 19 to 5; the rest are role text matched by the
unchanged urgency patterns ("immediate needs", "high volume of deals").

## Measured: the gate on the 10 stored research rows

1 of 10 passes (Vanta). Starburst, qualified earlier, is held for menu text.
Evidence weak (below 40% supported): 8. Anyscale is at 39%. These rows come
from the old research pipeline.

## Not measured, not done

- Gemini coverage and leadership discovery: needs an approved live run.
- Page confirmation of high-value claims (plan 2c) was added afterwards; see
  [page_confirmation_2026-12-05.md](page_confirmation_2026-12-05.md). The score
  and gate figures above predate it.
- Crawl and job discovery before Gemini (3a); thinking-budget benchmark (3e).
- Extra Hunter searches (4a). Today: 1 to 2 domain searches per qualified
  company. An IT-department search adds 1; looking up three named leaders adds 3.
- The decision-maker criterion still needs both official-site and LinkedIn
  validation, so readiness will rarely advance.
- `runs.started_at`, the job-summary field loss and polling log noise (2f).
- Workday listings can be silently partial (old and new code).
- Rebrand aliases are not yet used by the site crawler or source tiers.

## Behaviour to know before deploying

- Few companies will auto-qualify or hand off until evidence improves.
- Outreach's own `require_contact_email: false` would ignore `outreach_ready`.
- Excel, CSV and PDF still list contacts for held companies, marked not ready.
- Careers scraping reads up to 60 job pages per company.
