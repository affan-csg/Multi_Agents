# Job discovery is multi-source (2026-12-12)

An ATS board is one source of a company's open jobs, not a prerequisite for scoring them.

## Why

In the "8 concurrency test" run (`disc-c84b61f484c14fdb96252d6d9e7818b4`) three companies were scored with
zero job data (Hiring Need completeness 0, 45 of 100 points unscorable) while research held their openings:

| Company | Research found | What went wrong |
|---|---|---|
| NetSPI | 3 roles | UKG Pro Recruiting has no adapter; the careers page's only job source was an off-domain link the careers scrape refuses |
| Tempus AI | 15 roles on a Workday board | the site answered 429, and the board research cited was never used: `board_links()` did not know Workday, and cited addresses only fed the *guessed-token* probe |
| Aware | 1 role on its careers page | the link was `/job-descriptions/#spm`: no id, no job path segment, and the fragment was stripped |

## Audit: where information was lost

| Stage | Loss | Fixed by |
|---|---|---|
| research -> job discovery | `open_roles` (titles + source address) only used to add a "conflict" note | `research_jobs.claims()` / `lead_urls()`; claims are confirmed against employer pages or kept unverified |
| ATS detection | Workday/UKG/Recruitee/Breezy addresses not recognised in cited sources; hints fed only the probe | `ats.board_links()` knows every provider; `detect()` step 1f (`_cited_board`) |
| ATS detection | a careers address that redirects to a hosted board was scanned by body only | `_scan_urls` reads the final address |
| ATS detection | UKG, Recruitee, Breezy unsupported | `ats/ukg.py`, `ats/recruitee.py`, `ats/breezy.py` |
| careers scrape | job link needed an id or a job path segment; fragment dropped | `is_job_link` (description pages, other id forms, link text), `Anchor.fragment`, `section_entries` (open-positions headings) |
| careers scrape | off-domain job boards never read; JSON-LD only flat | `EXTERNAL_BOARD_HOSTS` (only when the company's own page links them); `jsonld_jobs` (any nesting) |
| orchestration | first success returned; failure of a source collapsed to UNKNOWN | one ordered, bounded chain; outcomes kept apart |
| persistence | unverified research roles never stored | stored (`source=web_search`, `ownership=unverified`), never counted |
| duplicates | URL-only de-duplication (collapsed UKG's openings; merged jobs sharing a page) | board id for ATS postings, URL+fragment otherwise, one-for-one title match across sources |

## The chain (`jobs_discovery.discover_jobs`)

1. **ATS** (detected from the company's site, or cited by research / a search and shown to be the company's).
2. **Careers pages** (and hosted boards the company's page links). A small ATS result that research says is larger also runs this.
3. **Parent company's board** (acquired companies).
4. **Research claims** checked against pages of the employer's own, read now.
5. **Grounded search** (`job_search`): one Gemini call at most per company, only when nothing was verified
   (and no first-party source says there are none) or too little was. Same single `GEMINI_API_KEY`, shared queue and usage
   tracking. A saved answer is reused for 7 days and survives an interrupted job. It is OFF by default: `RESEARCH_JOB_SEARCH=true` turns it on (after a live trial has been approved);
   `RESEARCH_JOB_SEARCH_MAX_CALLS` (default 10) caps one run; the call may take up to 300 s.

Every stage is caught, classified and recorded; the next stage still runs.

## Outcomes (`research_outcomes["_job_discovery"]`, notes prefix `outcome=`, run stats `job_discovery_outcomes`)

`verified_ats`, `verified_careers_page`, `verified_grounded_search`, `no_open_jobs_found`,
`incomplete_sources_inaccessible`, `failed_technical_error`. `hiring_signal` keeps `confirmed` / `none` / `unknown`:
`none` only when a source of the company's own was read and lists no opening; a search that finds nothing is
`no_open_jobs_found` with the signal still `unknown`. Scoring treats `unknown` exactly as before (missing data, not zero).

## What counts, and what never does

Counted by scoring = `posting_validation.is_current_validated_posting` (unchanged): an opening read on the employer's own
source, recently, ownership verified. Provenance is on every posting (`_csg_validation.discovered_via`:
`ats` / `careers_page` / `research_stage` / `grounded_search`, plus the source address and confidence).
A research or search result nothing of the employer's confirms is **unverified**: stored, shown, never counted.
A board cited by research/search counts only if it proves it is the company's: for vendor-provisioned tenants (Workday,
UKG) the tenant must be called by the company's name; for self-service slugs (Greenhouse, Lever, ...) the existing
ownership proof is still required.

## Not changed

`scoring.py`, weights, tiers, `qualify.py`, `icp.yaml`, the schema (no migration), Outreach, the hand-off gate.

## Limits

* UKG, Workday and similar boards are read through the endpoints their own job pages use; Workday's site terms discourage
  automated reading (existing scope decision).
* Boards that render only by script and have no public API or JSON-LD (iCIMS, Taleo, Jobvite, Phenom, Paycom, ...) are
  read only if their server-rendered pages list jobs; otherwise the grounded search may name them but they stay unverified.
* A rolled-back release cannot load companies saved with `ats_provider` `ukg` / `recruitee` / `breezy`
  (`AtsProvider` is a closed set; `tests/test_job_sources_detection.py` pins that this release loads them).
* The grounded search's prompt and reply handling are covered with stand-in model calls only; it has not been run live.


## Final review corrections (2026-12-12)

An independent review reproduced six defects; each is fixed and pinned by `tests/test_job_review_fixes.py`.

| | Defect | Correction |
|---|---|---|
| H1 | the stored view merged openings the pipeline counted (UKG `?opportunityId=`, roles sharing a page), so a rescore scored fewer jobs | one rule, `posting_validation.identity_key`, used by `jobs_discovery` and `db.get_validated_postings` |
| H2 | `hiring_signal="none"` for a board only cited by a source, and beside an unconfirmed careers link or research claim | a cited board is like a guessed one (an empty one shows nothing); `none` needs a quiet first-party source **and** nothing left unconfirmed |
| H3 | pages under an "open positions" heading ("Become a Partner", "Staff Directory") counted as verified | the upgrade needs a job-like address or an apply control on the page; narrower title nouns, a non-job phrase list, "Join our team" no longer opens a section |
| H4 | a resumed job repeated the paid search (the first company save overwrote the ledger) | the ledger is restored before the first save; an earlier paid answer is carried through a run that does not search |
| H5 | one opening counted twice, two counted as one | titles with different location tails are different jobs; claims match one listing entry each; cross-source merge uses the same matcher |
| H6 | the vendor's homepage ("Powered by Lever") and other tenants on a shared host read as the company's board | `job_links.board_scope`: a linked board is that tenant only |
| M7 | 120 s timeout; a reply with an object where a list was asked raised | 300 s; a tolerant parser, and a non-object reply is a failed search |

Decisions applied: the search is off by default and capped at 10 calls per run; a search lead counts only when the
search's grounding returned its address (the company's own careers pages a search names are still read directly).
Not changed: scoring formulas, qualification, the Dashboard, Outreach, any schema.

## Status wording (2026-12-12)

The Dashboard no longer says "every ATS/careers-page/search method was exhausted" or "a verified ATS board was read"
whatever happened. One module (`Dashboard/src/jobDiscovery.ts`, `components/JobDiscoveryStatus.tsx`) turns the stored
outcome, the hiring signal and the discovery ledger into one of: verified (and how it was found), no open roles (a source
of the company's own says none), no open roles found (not a confirmed zero), incomplete (with the causes: search not run,
run budget spent, quota, sources refused, no careers page reachable, a board nothing showed was theirs), technical failure,
or, for an older run that recorded no outcome, only what its signal says. Verified postings and unverified stored leads are
counted apart (company page, `reqs_verified` / `reqs_unverified` in the run stats, the CLI funnel). The raw `outcome=` slug
stays in storage and is shown as its label in the Dashboard, the hand-off reason (`job_data_conflict`), the PDF and the CLI
(`csg/job_outcomes.py`). No stored value, API field name, score or qualification rule changed; `tests/test_job_outcomes.py`
and `Dashboard/src/jobDiscovery*.test.ts*` pin the wording and fail if the two sides drift.

## Second review follow-up (2026-12-12)

| # | Problem | Fix |
|---|---|---|
| R1 | rows saved with `ukg`, `recruitee` or `breezy` could not be loaded by the previous release (`AtsProvider` is a closed list), so a rollback broke the company page, rescore and exports for those companies | the three values are accepted by `models.AtsProvider`; `tests/test_ats_provider_compatibility.py` needs nothing but `csg.db` and `csg.models`, so the same two files ship alone as a compatibility release **before** this one (as `6930ae4` did for Oracle) |
| R2 | a cited Workday/UKG board counted as the company's on an acronym of its name (`asg` for "Alpha Systems Global"), or on a site name on another company's tenant | `ats.board_is_named_by_token` compares only the tenant (Workday: the first part; UKG: sub-domain and tenant code) with the domain's first label or the whole normalised name; an acronym is still a lead but never an identity |
| R3 | six unrelated cited boards used up the six checks, so a real board cited seventh was never read | cited boards are filtered for resemblance to the company first, then capped (`MAX_LEAD_BOARDS`) |
| R4 | a board found by its cited address was kept but never looked for again | `detect_for_company` adds it to the leads, so it still has to answer, be named for the company and pass the ownership proof |
| R5 | a stored search answer was reused for 7 days whatever it was an answer to | the stage carries `key` = domain, normalised name, prompt fingerprint (`job_search.search_key`); only an answer with the same key is reused; an empty answer for 2 days (`EMPTY_REUSE_DAYS`), one that named openings for 7 |

The key does not include the research claims or addresses given to the prompt: a new claim alone does not repeat a paid
search. Not changed: snapshot history (R6: the ledger's timestamps still change the digest), scoring, qualification,
Outreach, schemas. The search stays off (`RESEARCH_JOB_SEARCH=false`).

Deploy order: (1) the compatibility release (the `AtsProvider` line and its test); (2) this release. Rolling back from (2)
to (1) is safe for every board value this release writes. Rolling back to the release before (1) is not, for UKG,
Recruitee and Breezy rows.
