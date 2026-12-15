# CSG Agents — Project Guide for Claude Code

This is a three-agent system for autonomous prospecting and outreach. Each agent is independent and uses its own Supabase project.

## Quick reference

| What | Where | Tech stack | Database |
|------|-------|-----------|----------|
| Company discovery, scoring, qualification | [Research_Agent/](Research_Agent/) | Python, FastAPI, Typer CLI | Supabase (own project) |
| Email campaigns, drafting, sending; reply handling; learning & optimization | [Outreach_Agent/](Outreach_Agent/) | Python, FastAPI, Typer CLI | Supabase (own project) |
| Unified UI for both agents | [Dashboard/](Dashboard/) | React, Vite, TypeScript, Recharts | None (API-only) |
| Backend composition layer (mounts both agents on :8000) | [Server/](Server/) | Python, FastAPI | N/A (proxy only) |

## Code structure

```
Research_Agent/
├── src/csg/
│   ├── api.py              # FastAPI routes + WebSocket job progress (/jobs/{id}/ws)
│   ├── cli.py              # Typer CLI (csg discover | report | show | qualify | contacts | export | suppress | dedupe-report)
│   ├── discover.py         # Run orchestration (discover -> research -> ATS/jobs -> score -> qualify -> contacts -> Outreach hand-off)
│   ├── discovery/          # Company discovery + firmographics (Gemini grounded search; Groq+Tavily fallback; Gemini key rotation; domain resolver; exclusion.py = pre-discovery exclusion classifier)
│   ├── ats/                # ATS detection/fetch: Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Workable, BambooHR, Rippling, Oracle Recruiting, UKG Pro Recruiting, Recruitee, Breezy, ADP Workforce Now (linked boards only)
│   ├── js_render.py        # Optional headless-browser read of a script-drawn careers page (Playwright; off unless installed)
│   ├── egress.py           # The browser's loopback proxy: public addresses only, checked on every connection
│   ├── redetect.py         # `csg redetect-ats`: append-only re-reading of older companies' job sources (no model, no scoring change)
│   ├── source_access.py    # Why job sources could not be read (Blocked 403 / Rate limited 429 / ...), computed at read time; the audit
│   ├── jobs_discovery.py   # Multi-source job discovery: ATS -> careers pages -> research claims -> grounded search; outcomes + ledger (hiring_signal)
│   ├── job_search.py       # Grounded (Gemini + Google Search) job lookup, last resort; one call/company, shared queue, per-run cap
│   ├── job_outcomes.py     # Readable labels for the job-discovery outcomes (notes, hand-off reasons, PDF, CLI); the Dashboard's jobDiscovery.ts says the same
│   ├── job_display.py      # Where an opening came from (Greenhouse ... Careers page, Google Search) and whether its link is the job's own page or only a listing page; sent with each posting; mirrored in the Dashboard's jobDiscovery.ts
│   ├── research_jobs.py    # Research-stage open_roles reused as leads/claims (never verified until an employer page shows them)
│   ├── dedupe.py           # Global company de-duplication (domain/name normalization, dedupe-report)
│   ├── geo_scope.py        # State parsing + run scope (stored HQ state vs a run's region; a region/hub is never an HQ state)
│   ├── recovery.py         # Rejected values kept as labelled candidates, then confirmed on the page they cite or on the company's own site (page_verified); never scored or handed off
│   ├── scoring.py          # ICP-based scoring + tiering (A/B/C/D)
│   ├── qualify.py          # LLM qualification (pain_summary / recommended_angle), attempt ledger
│   ├── contacts.py         # Hunter.io contact discovery
│   ├── delivery.py         # US / LATAM / Pakistan delivery-fit classification
│   ├── export*.py          # CSV/JSONL (export.py), Excel, PDF exports
│   ├── outreach_client.py  # HTTP client for the Outreach hand-off
│   ├── usage_tracker.py    # API usage / quota tracking (api_usage table)
│   ├── models.py           # Pydantic models
│   ├── db.py               # Supabase PostgREST client
│   └── config.py           # Env + ICP loading
├── tests/                  # 323 offline tests
├── schema.sql              # Current DB schema
├── migrations/             # 001-005 SQL migrations
├── prompts/qualify.md      # Qualification prompt
├── vercel_app.py           # Vercel entrypoint (mounts the app at /research)
└── config/icp.yaml         # Ideal Customer Profile

Outreach_Agent/
├── src/outreach/
│   ├── api.py              # Core FastAPI routes (import, campaigns, items, bookings, jobs); includes the routers below
│   ├── cli.py              # Typer CLI (import-prospects, campaign/item/conversation/calendly/automation subcommands)
│   ├── ingest.py           # Prospect import + campaign creation
│   ├── personalize.py      # Email drafting/revision (tiered: qualify data -> cached research -> web search -> template)
│   ├── pipeline.py         # Sending
│   ├── channels/email.py   # SMTP sender (multi-account)
│   ├── research_client.py  # HTTP client for the Research Agent
│   ├── conversation/       # Reply handling: IMAP inbox, classifier, matcher, responder, follow-ups, per-campaign settings
│   ├── automation/         # Scheduled loop: Calendly sync + inbox read + follow-ups (DB lease, AUTO_SYNC_ENABLED)
│   ├── calendly/           # Calendly API client, sync, webhook receiver, routes
│   ├── analytics/          # Read-only /analytics/v2 (per-sender/campaign/prospect metrics)
│   ├── learning/           # Feedback learning from edits & outcomes (/learning/*)
│   ├── optimization/       # Campaign-level strategy optimization (/optimization/*)
│   ├── models.py           # Pydantic models
│   ├── db.py               # Supabase PostgREST client
│   ├── config.py           # Env + outreach.yaml loading
│   └── gemini_keys.py      # Gemini key rotation
├── tests/                  # 724 offline tests
├── prompts/                # LLM prompts (outreach email variants, reply classify/reply/follow-up)
├── config/outreach.yaml    # Sending accounts, personalization, research API base, limits
├── schema.sql              # Current DB schema
├── migrations/             # 001-010, 014, 014b SQL migrations
└── vercel_app.py           # Vercel entrypoint (mounts the app at /outreach)

Dashboard/
├── src/
│   ├── agents/             # Typed HTTP clients (research, outreach, analytics, learning, optimization, calendly) + registry.ts
│   ├── pages/
│   │   ├── Home.tsx
│   │   ├── research/       # Runs (RunConfig), Companies, CompanyDetail, SavedLists, Contacts, Analytics, Settings (+UsageTab)
│   │   └── outreach/       # Prospects, Campaigns, CampaignDetail (kanban), Calendly, Analytics (+AnalyticsDashboard), Learning
│   ├── components/         # Nav, PasswordGate, drawers, modals, charts, ui.tsx design system
│   ├── hooks/useCachedFetch.ts  # Stale-while-revalidate data layer
│   ├── auth.ts             # Login token handling (sessionStorage)
│   ├── router.ts           # Path-based routes
│   ├── App.tsx             # Root
│   └── main.tsx            # Entry point
├── vercel.json             # SPA rewrite
├── package.json
└── tsconfig.json

Server/
├── app.py                  # Composition layer: mounts both agents, dashboard auth, CORS, scheduler lifespan
└── tests/                  # test_single_port.py (mounting, lifespans, WebSockets, CORS, auth, DB isolation)

Repo root: Dockerfile (Railway/Render image running Server), vercel.json (Vercel multi-service config),
Makefile, run.txt (copy-paste run commands), .github/workflows/ci.yml, QUICKSTART.md, DEPLOYMENT.md,
CONTRIBUTING.md, SECURITY.md.
```

## Development workflow

### Start the API, Research worker, and dashboard
```bash
# Terminal 1: Both APIs on :8000 via Server composition layer
python -m venv .venv
.venv\Scripts\activate  # Windows
source .venv/bin/activate  # macOS/Linux
pip install -e Research_Agent -e Outreach_Agent -e Server
python -m uvicorn app:app --app-dir Server --reload \
  --reload-dir Research_Agent/src --reload-dir Outreach_Agent/src \
  --reload-dir Server --port 8000

# Terminal 2: Durable Research job worker
python -m csg.worker

# Terminal 3: Dashboard on :5173
cd Dashboard && npm install && npm run dev
```

### Environment files
Each project has a `.env.example` — copy to `.env` and fill in:
- **Research_Agent/.env**: `RESEARCH_SUPABASE_*`, `GEMINI_API_KEY` (+ `_2`, `_3`), `TAVILY_API_KEY`/`GROQ_API_KEY` (discovery fallback), `ANTHROPIC_API_KEY`, `HUNTER_API_KEY`, `OUTREACH_API_BASE` (enables auto hand-off)
- **Outreach_Agent/.env**: `OUTREACH_SUPABASE_*`, `RESEARCH_API_BASE`, `SMTP_*`, `IMAP_*`, `OUTREACH_FROM_*`, LLM keys, `CALENDLY_*`, `AUTO_SYNC_*`, extra senders via `SENDERn_*`
- **Dashboard/.env**: `VITE_API_URL` (backend origin; `/research` and `/outreach` are appended)
- **Server/.env**: `DASHBOARD_PASSWORD` (login password; unset = protected routes return 503), optional `CSG_API_BASE`

### Running tests
```bash
cd Research_Agent && pytest        # Offline, no secrets needed
cd Outreach_Agent && pytest        # Offline, includes conversation + learning tests
cd Server && pytest                # Composition layer tests (needs all three packages installed in the active venv)
cd Dashboard && npx tsc -b --noEmit  # Type checking only
```

## Key architectural decisions

1. **Three independent agents**: Each owns its database, code, and business logic. No cross-agent coupling beyond API calls.
2. **Server = composition layer only**: Routes `/research/*` → Research Agent, `/outreach/*` → Outreach Agent. No business logic. Can be swapped for separate services if needed.
3. **Dashboard = browser-only SPA**: No backend, no database. Calls agent APIs directly from the browser.
4. **Conversation Agent ≠ separate agent**: A sibling module inside Outreach Agent (shares the same database). Automatic replies/follow-ups run in the same process as campaign sending.
5. **Learning & Optimization = fully additive**: Two independent, read-only sibling modules inside Outreach. They observe outcomes and feed guidance into future drafts, but neither blocks nor modifies the pipeline.

6. **Dashboard auth lives in Server**: `DashboardAuthMiddleware` in `Server/app.py` guards every route (HTTP and WebSocket) except `/auth/login` and the Calendly webhooks, using an HMAC token derived from `DASHBOARD_PASSWORD`. Loopback calls without an `Origin` header (the Research<->Outreach hand-off) bypass it. Standalone agent processes have no auth.
7. **Background automation is opt-in**: with `AUTO_SYNC_ENABLED=true` the Server lifespan starts `outreach.automation.loop`, which syncs Calendly, reads IMAP and runs follow-ups on a DB-leased interval (state in `automation_state`). Off by default.
8. **Global company de-duplication (Research)**: discovery looks for *new* companies. Before research, each candidate is judged by one classifier (`csg/discovery/exclusion.py`, used while searching and again after) and the run tops up with further searches until it has the requested number of eligible companies or the region is exhausted (`csg/discover._discover_candidates`). Left out: a company qualified in any run, suppressed or disqualified (every state); one researched in a state the run covers, qualified or not (`researched_in_state`, by accepted HQ state, never by a hub); one with no known state that this same region's search already surfaced (`same_search_unlocated`, reported apart because it claims no state); and one found by this run's own region in an earlier run wherever its headquarters turned out to be, in another state or outside the US (`researched_in_region`: the stored discovery region equals the run's, so a region is never researched twice for one company). A company stored under another region whose headquarters is not in this run's states, or one with no stored region and no known state, stays eligible and re-enters with its stored research reused. One company is one record: a shared domain, a domain it is proven to own (`_identity.aliases`) or the same name or legal name (`csg/discovery/identity.py`) is left out inside a discovery batch (`same_company_in_batch`) before research, and again after research has said who each company is; stored aliases are matched too. A resumed run's own companies, those scored under it, named for it on the saved company (`research_outcomes._run_claims`, written when the run saves the company, so a run with no job, such as a command-line run, needs no checkpoints) or with an `enrich:` checkpoint of its job (`discover._own_run_domains`), are never duplicates of themselves; a company another job saved meanwhile still is. Domain is the identity, name a guarded fallback, `claim_company`/the `domain` primary key are the race guard, and step 1b re-applies the classifier. `RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED=false` restores the single pass. See `csg/dedupe.py`, `csg/geo_scope.py`, README "Global company de-duplication".

## Common tasks

### Add a new Research Agent API endpoint
1. Add route in `Research_Agent/src/csg/api.py`
2. Add test in `Research_Agent/tests/test_*.py` (for DB-touching tests copy the in-memory fake PostgREST pattern in `test_db_roundtrip.py`; Research has no `conftest.py`)
3. Update `Research_Agent/README.md` if user-facing
4. Dashboard automatically picks it up if it's registered in `src/agents/research.ts`

### Add a new Outreach Agent feature
1. Add domain logic in `Outreach_Agent/src/outreach/<module>/`
2. Add/update Supabase schema in `Outreach_Agent/schema.sql` (or create a migration)
3. Add tests using the in-memory PostgREST fixture in `Outreach_Agent/tests/conftest.py`
4. Add API route in `Outreach_Agent/src/outreach/api.py`
5. Optionally add Dashboard UI in `Dashboard/src/pages/outreach/`

### Deploy to production
See [DEPLOYMENT.md](DEPLOYMENT.md).

### Extend the Dashboard with a new agent's pages
1. Add client in `Dashboard/src/agents/<agent>.ts` (mirroring `research.ts`)
2. Add registry entry in `Dashboard/src/agents/registry.ts`
3. Add pages in `Dashboard/src/pages/<agent>/`
4. Wire routes in `App.tsx` and nav in `components/Nav.tsx`
5. Existing agents' code doesn't change.

## Database schema

Both agents use PostgreSQL via Supabase PostgREST (service-role key, backend only):

**Research Agent** (`Research_Agent/schema.sql`):
- `runs` — research runs (id, label, region, status, stats)
- `companies` — one row per company, keyed by canonical bare-host `domain` (firmographics, ATS, `hiring_signal`, outreach-readiness flags)
- `discovery_sources`, `job_postings`, `scores` (per run), `qualifications` (successes), `qualification_attempts` (success/failure ledger), `contacts`, `saved_companies`, `suppression`
- `run_company_matches` — companies a later run found that already existed (global de-duplication; migration 005)
- `research_snapshots`, `research_posting_versions`, `research_score_records` and related `research_*` history tables — append-only, written only through database functions, kept when a run is deleted (migration 017)
- `api_usage` — provider call/quota tracking
- Top-N advancement (`handoff.select_top_n`, `handoff.advancement`): a run ranks its Tier A/B companies (not disqualified, score lineage recorded) by score and takes the first N (`auto_qualify_top_n`, or the run's own Top N), or, when the run asks for a tier instead of a count (`auto_qualify_tiers`: `A` = every Tier A, `AB` = every Tier A and B; the form's "All Tier A" / "All Tier A + B", never together with a count: the request and `run_discovery` refuse both), every company of that tier in the same rank order (`handoff.select_top_n(..., tiers=)`, the tier recorded beside the selection; the tiers are the ones scoring assigned). That one selection is recorded as the `advancement` job checkpoint and drives qualification, contact lookup, the Outreach import and campaign (`domains`), the company page and the exports. A selected company advances with or without a contact email, qualification, strong evidence or clean job data; the checks below still run and are returned as `handoff.advisories` / `stats.advanced_with_notes` (review notes, never "Not ready"). Every entry point records it through the same `handoff.select_run`/`record_selection` (dashboard/API jobs via their checkpoint store; the command line via a finished `run_record` job row; `csg select-top RUN_ID [N]` for a run that has none; a resumed run keeps what it recorded). The record is write-once: migration 019 refuses a second `advancement` checkpoint for a run (HTTP 409) and any change to the first, a writer that loses the race adopts the recorded selection (`handoff.record_or_adopt`), and a read error is never "none recorded" (`handoff.recorded_checkpoint(..., strict=True)` raises `SelectionReadError`: the stage selects, spends and hands over nothing, `select-top` records nothing, the route answers 503). A recorded selection is always reused as its exact list, never rebuilt from today's score rows: a company whose score row is gone stays in it and is reported (`score_record_missing`). The company page and the hand-off exports tell an unreadable selection from a missing one: `handoff.selection` is `recorded`, `none` (never recorded) or `unreadable` (`handoff.selection_state`); unreadable withholds contacts with the reason `selection_unreadable`, and the exports and export routes stop (503) instead of writing a file that looks like "none". `Research_Agent/docs/advancement/verify_019_readonly.sql` is a read-only check that migration 019 is applied and its guard enabled. Outreach never selects: a run-associated import asks `GET /runs/{id}/advancement`, admits only those companies (with or without `domains`) and refuses a run with no recorded selection; every normal campaign, with or without a research run, takes only prospects stamped `advanced` (a prospect cached before the selection existed must be re-imported; the synthetic test campaign is separate). Tier A/B beyond the cap (`stats.not_advanced_beyond_cap`), Tier C/D and runs with no recorded selection keep the full rule below. In Outreach a selected prospect with weak research (`handoff.review_required`) or no contact is held in `needs_review` (never sendable until a person approves it and a contact exists)
- Readiness gate (`csg/handoff.py`): automatic qualification and `outreach_ready` require adequate evidence and no job-data conflict; readiness also requires a score and qualification in that run. Contacts alone never suffice
- Display rule (`csg/found_values.py`, Dashboard `fieldGaps.ts`): a value research found is shown as **Verified** everywhere a person reads it (company page, assessment, dossier, Excel/PDF/CSV), including a value kept only as a `candidate`; a field with no value is **Not Found**. It is display only: stored statuses, scoring, qualification, the hand-off gate and the JSONL contract are unchanged, so never reintroduce "unverified"/"needs review" field labels and never implement the rule by rewriting stored records
- Page confirmation (`csg/page_confirmation.py`) and page recovery are second passes and are **on by default** (switched off with `page_confirmation: {enabled: false}` in the ICP config and `RESEARCH_PAGE_RECOVERY=false`). They annotate evidence with `page_check`; unsupported or contradicted claims never count as supported evidence for the gate. Tests stub the fetcher (`tests/conftest.py`)
- Freshness (`csg/freshness.py`) and posting activity (`csg/posting_validation.py`): present-tense claims need recent evidence; a posting counts only if its source was read within 14 days. Contacts leave Research only for ready companies (`handoff.release`); `/review-contacts` is the review path. Rescores take one research run's postings and refuse stale ones
- Claim quality (`csg/claim_quality.py`) and reply journal (`csg/discovery/reply_journal.py`): customers need case-study proof, hiring fit must name hiring or a staffing arrangement, every model reply is saved on arrival, and a stage that never got its answer is not finished work. See `Research_Agent/docs/research_quality/live_test_fixes_2026-12-06.md`

- Site first, candidates and the market stage (`csg/recovery.py`, `site_profile.read_site`, stage `market`): the company's own site is read before the model is asked (`RESEARCH_SITE_FIRST`); a value the provider found but could not ground is kept on its field as a `candidate` and accepted only when the page it cites, or the company's own pages, state it under the page-confirmation authority and freshness rules (`verification: page_verified`, `RESEARCH_PAGE_RECOVERY`); a reply with no grounding data is asked once more (`RESEARCH_EMPTY_GROUNDING_RETRIES=1`, `tests/test_grounding_recovery.py`): the retry is used only if it is grounded, what only the first answer said is still kept as `model_reported` (`research._keep_first_answer`), and a `model_reported` claim never counts toward corroboration (`evidence_strength.ungrounded`); one extra gap question covers only lost fields. The `market` stage asks for products, named customers, partnerships, recent news, initiatives and stated challenges. `Research_Agent/scripts/replay_saved_replies.py` replays a cloud job's saved replies offline (GET only) to measure coverage. A stage whose answer arrives ungrounded and whose candidates neither the cited page nor the company's own site confirm gets one independent re-ask (`csg/reground.py`, `RESEARCH_REGROUND`, `RESEARCH_REGROUND_MAX_CALLS`): the earlier values are not shown, the reply is stored separately, and a value is accepted only through the ordinary grounded rules; otherwise the first candidate is kept untouched with the second answer beside it. Page verification of descriptive fields also needs a sentence that states the field about the company, no footnote or corrupted text, and recent evidence. See `Research_Agent/docs/research_quality/final_test_recovery_2026-12-06.md` and `followup_reground_and_strict_verification_2026-12-09.md`
- First-answer acceptance (`csg/recovery.accept_model_reported`, `RESEARCH_MODEL_REPORTED`, default on): a shape-valid value Gemini returned with a source URL that grounding could not tie to it (no metadata, URL outside the grounded sources, segment or excerpt that does not state it) is accepted on the first answer as `verification: model_reported` -- low confidence, source URL and excerpt kept, provenance `source: model_reported`, counted apart from `verified` (`counts.model_reported`), never page-verified, never in `SUPPORTED_CLASSES` (it is still displayed as Verified; see the display rule). It still passes every judgement rule (corrupted text, financial concept, conflicting claims, website host, call to action); a value refused by one stays a candidate and still sends the company to `needs_review` (`_HARD_REJECTION_CODES`). A value with no source URL stays a non-demoting candidate. An answer without grounding is finished work (`_grounding.model_reported_stages`), not re-bought, re-asked or sent to review for that alone. Re-grounding is off by default (`RESEARCH_REGROUND=true`, `RESEARCH_REGROUND_MAX_CALLS=2` restore it, with `RESEARCH_MODEL_REPORTED=false` for the old candidate path). The gap call is at most one per company (`RESEARCH_GAP_RECOVERY_CALLS = 0`) and asks only for fields the provider never answered (`not_returned`/`not_searched`); a field still unanswered afterwards, or reported absent, is `searched_but_not_found`, which is final: `stored_enrichment_is_terminal` ignores `missing_fields` and re-opens only on `blocking_fields`/`review_fields` or a new `ENRICH_REQUEST_VERSION`. Hand-off: `research_coverage_low` and `research_evidence_weak` are advisories (`handoff.ADVISORY_ONLY_CODES`), never blockers and never `review_required`; contradiction, menu text, job-data conflicts and a missing company record still block or hold.
- Identity, headcount bands and source authority (`csg/aliases.py`, `csg/headcount.py`, `csg/source_authority.py`, `csg/references.py`): a home-page redirect that names the same company is stored as `_identity` before any source is graded; "500 to 999 employees" is a band (the stored integer is its lower bound, `ProvenanceValue.range` keeps the band); one source of a kind that can settle the claim is enough, a database never is alone; a quotation is shown only if a page read produced it, the provider's sentence is labelled as such; held companies' contacts are on a separate Excel sheet. Off-by-default live-test switches: `RESEARCH_GEMINI_THINKING_LEVEL`, `RESEARCH_COMPACT_ANSWERS`, `RESEARCH_ENRICH_CONCURRENCY`. See `Research_Agent/docs/research_quality/consolidated_2026-12-06.md`
- Research completeness and accuracy (2026-12-10; plan and results in `Research_Agent/docs/research_quality/system_wide_plan_2026-12-10.md`): four stages, then two follow-ups (people, business: `csg/coverage.py`, `RESEARCH_SPLIT_FOLLOWUP`). A stage with no usable answer is asked once more (`RESEARCH_STAGE_RETRIES`, timeout `RESEARCH_ENRICH_TIMEOUT_SECONDS`, default 300). Source links are never truncated, and a redirect link the model garbled is repaired or removed. Titles and names are compared through `csg/titles.py` (abbreviations, joined titles, nicknames). A held-back leader is shown when its cited page states it, or two publishers (one authoritative) name it (`recovery.confirm_held_people`, `RESEARCH_CONFIRM_PEOPLE`); a future start date marks the person incoming (`csg/recency.py`). `csg/consistency.py` adds notes beside values (old source, disagreeing headcounts, database share-class labels, department names as "roles", job-board openings) and never changes a stored value (`RESEARCH_DATE_SOURCES`). Measure changes with `scripts/replay_all.py` (replays every saved Gemini reply with recorded web pages; no model call, no database)
- Accuracy rules (2026-12-10, `tests/test_research_accuracy.py`): a purchase the company made is never its funding (`recency.deal_side`); contract wording and legal pages are not products or services (`claim_quality.offering_problem`); a headcount is grounded only by text that gives the number as a number of people; revenue, ARR and headcount more than 18 months old are labelled "may be out of date"; spellings of one leader are one person (`titles.same_person`); a cited page that returns 404/410 is marked and another source shown, nothing deleted (`csg/source_links.py`, `RESEARCH_CHECK_LINKS`); Oracle Recruiting boards (`csg/ats/oracle.py`) are used only when the company's site links them or the board itself names the company
- Multi-source job discovery (2026-12-12, `Research_Agent/docs/research_quality/job_discovery_multi_source_2026-12-12.md`, `tests/test_job_sources_*.py`): an ATS board is one source, never a prerequisite. `jobs_discovery.discover_jobs` runs ATS -> careers pages (job links by address or text, "open positions" sections, JSON-LD, hosted boards the company's own page links) -> parent board -> research `open_roles` checked against employer pages (`research_jobs`) -> one grounded Gemini search (`job_search`) only if nothing is verified; it is OFF by default (`RESEARCH_JOB_SEARCH=true` enables it, `RESEARCH_JOB_SEARCH_MAX_CALLS` caps a run, default 10) and a search lead counts only if the search's own grounding returned its address. Boards research or a search cited are detected (`ats.detect` step 1f) and count only if they prove they are the company's (Workday/UKG tenant named for it; others need the ownership proof). Anything no employer page confirms is stored unverified (`source=web_search`) and never scored. Outcome (`verified_ats|verified_careers_page|verified_grounded_search|no_open_jobs_found|incomplete_sources_inaccessible|failed_technical_error`) is in `research_outcomes._job_discovery`, the notes and `job_discovery_outcomes`; `hiring_signal` is still confirmed/none/unknown and scoring is unchanged. The pipeline and the stored view (rescore, API, exports) count openings by one rule (`posting_validation.identity_key`); `hiring_signal=none` needs a first-party source read and nothing left unconfirmed (a board only cited or guessed shows nothing); a hosted board is the company's tenant (`job_links.board_scope`), never the vendor's site or the whole shared host. A person never reads the raw `outcome=` slug: the stored note keeps it, and the Dashboard (`jobDiscovery.ts`, `JobDiscoveryStatus`), the hand-off reason, the PDF and the CLI show its label (`job_outcomes.readable_notes`); run stats carry `reqs_verified` / `reqs_unverified` beside `reqs_fetched`, and the company page counts verified roles apart from unverified leads. Tests never reach Gemini (`RESEARCH_JOB_SEARCH=false` in `conftest.py`; `tests/test_job_review_fixes.py` pins the review fixes). One opening is one record whichever source found it (`posting_validation.merge_listing_entries`: a careers page's listing text, a research role it confirmed and the job's own page are one, the richest kept, in the pipeline and in the stored view); an expiry before 2000 (`validThrough: 1970`) is a placeholder, not a closing date; every posting carries `source_label` and `url_kind` (`job_display.py`), the company page lists every verified opening with its source and a link only when it is the job's own page (a listing address is labelled "Listing page"), and Hiring Models receives each opening (`tests/test_job_source_display.py`, `Dashboard/src/jobSources.test.tsx`). A printed date ("Posting Date: 11/19/2026") is read (`ats._common.parse_listed_date`) only when its order is certain, so "03/04/2026" is no date; the Excel list has a "Job Source" column beside "ATS Provider"; title matching is checked against pairs that must stay two jobs (`tests/test_job_dates_and_dedupe.py`: `same_title` needs the same words, `_contained` refuses seniority, other-role and specialising words).
- Job boards (`tests/test_job_boards.py`): a guessed board's openings count only with proof it is the company's (`ats/ownership.py`: declared website, openings giving the company's address, a link to it, or a matching published name); an Oracle site in a web address is translated to its site code first (Oracle answers an unknown site with every site's jobs); an Oracle board once found is tried again on later runs on the terms it was first accepted (the address cannot be guessed, and research does not always cite it): it is kept in `research_outcomes._oracle_board` beside any careers page of the company's own, even through a run that cannot read it, and fills `careers_url` when that is empty; a board not read to the end is recorded and shown as incomplete (`ats/_common.Listing`, "at least N"); Oracle full descriptions are read for up to `RESEARCH_ORACLE_DETAIL_LIMIT` (500) openings, technical roles first; `job_postings` is read in pages and written in batches (`db.select_postings`)
- Job links, careers hosts, locations and vendors (`tests/test_job_links_locations_vendors.py`): a role research reported that the company's own page shows keeps the opening's own address when the page links one (`job_links.page_jobs` returns each job with its anchor or structured record; `jobs_discovery._confirmed_claim_posting` uses it only when it is a job link or a JSON-LD address on a host the company owns and is not the listing page itself, as `link:<hash>`, the id the careers scrape gives the same job, so it is one posting) and is otherwise the `entry:` listing entry on that page. The careers stage also tries `careers.*`/`jobs.*` of the company's domains and up to `MAX_DETECTED_PAGES` careers pages ATS detection already read (`ats.diagnostics.read_pages`: this run's log, then the stored `_ats_detection`), after every address it tried before; each is still read only if it is the company's own (`_read_listing`), and a guessed host that does not answer is never counted as an inaccessible source. A job page's location is read only just after its heading (`job_links.detail_location`: a labelled field, or a place followed by the kind of employment; a place beside a department, prose, or two readings that disagree give nothing); structured data keeps every place it lists, and a remote job (`TELECOMMUTE`) is located by the countries it names for applicants or is plainly "Remote" (`jobs_discovery._jsonld_location`). A stored location is read by scoring too (`scoring._location_class`, `_states`): a listing of several places ("Austin, TX; Toronto, Canada", "Canada or US") is read place by place, so any US place makes it US presence and it is foreign only when every readable place is; a bare city, "Remote" or a code that could be a state or a country is never US presence, names are matched as whole words ("Lausanne" is not "usa", "Indianapolis" is not "india", "New Mexico" is not Mexico), a code beside a foreign city is that country's ("Mumbai, IN" is India, and its "IN" is no state), and a name shared with a US place is that place only with its own state code ("Dublin, OH" is Ohio, "Dublin, Ireland" is not) (`tests/test_location_class.py`). The regional-hiring taxonomy, openness and scoring formulas are unchanged. Comeet (`comeet.co`/`comeet.com`) and Paycor Recruiting (`recruitingbypaycor.com`) are unsupported vendors (`ats.diagnostics.UNSUPPORTED_VENDORS`, said as "not supported", never an ATS) and hosted boards by tenant (`job_links.EXTERNAL_BOARD_HOSTS`, `clientId` is a tenant query): a board the company's own page links is read under the rules every hosted board has, and another tenant's board is never the company's.
- Restarts and run counters (`csg/run_report.py`, `tests/test_run_recovery.py`): a worker that stops after saving researched companies but before scoring them loses nothing; the takeover resumes from the job's checkpoints with no research or search repeated. `pipeline.run` skips what an earlier segment scored and `run_report.recover_prior_results` adds what those companies contributed (scored, tiers, ATS, job-discovery outcomes, requisitions, `company_outcomes` with `scored_before_restart`) from the rows they persisted, so a restarted run reports what an uninterrupted one does and `runs.notes` says so. Counters are never estimated: the run's "no ATS board found" figure is what detection itself recorded (`_ats_detection.board_detected`, saved with every company), and a restart that skipped companies scored before that fact existed reports `no_ats` as `null` with `no_ats_unavailable` beside it instead of a partial number. A run that saved companies and stopped before scoring them, with or without a job, is finished from what it saved: `csg resume-run RUN_ID [--dry-run]` (`db.unscored_run_companies`, then `discover.resume_stalled`) repeats no search and no research. The run record (`db.RUN_CLAIMS_KEY`) only accumulates (`db.upsert_company` keeps the runs already named), is left out of a snapshot's content hash, and a company saved before it existed and with no checkpoint is never guessed to belong to a run.
- Job-discovery causes (`jobs_discovery._causes`, `_job_discovery.causes`, `tests/test_ats_failure_classification.py`): what happened is said as what happened. A board read that came back empty because it refused, throttled or was down is `unreadable` (`ats._common.Listing.unreadable`), counted as an inaccessible source, never an empty board and never `hiring_signal=none`. A page identical to one already read, or only the home page, is `no_careers_page`, not "careers page reachable". Causes (`source_unreadable`, `no_careers_page`, `roles_unconfirmed`, `ats_not_detected`, `web_search_not_run`, ...) change no outcome, signal or count. A job-board vendor with no adapter (iCIMS, Jobvite, ...) whose address a careers page carries is recorded as `ats_vendor_hint`, said as "not supported", never an ATS. The `incomplete_sources_inaccessible` slug is unchanged; its label no longer claims a source was unreadable when none was.
- Hiring-model regions (`research_assessment_generation._regions_for_posting`, `tests/test_hiring_location_matching.py`): the United States is read from "Remote - US", "Remote U.S.", "US Remote" and the like in a posting's location (an upper-case acronym, never in description prose), and a country the board states in its own fields (`addressCountry`, `country`, `countryCode`) counts the same; a city alone, another country and the pronoun "us" say nothing. `openness` stays unassessed by the automatic pipeline, and the Dashboard says so once instead of repeating empty evidence, confidence and "Not Found" lines (`opennessAssessed`, `regionalHiringText`).
- Unreadable sources and the audit (`csg/source_access.py`, `scripts/unknown_ats_audit.py`, `tests/test_source_access.py`, Dashboard `sourceAccess.test.tsx`): a company whose sources could not be read says so instead of "ATS unknown": `Blocked (403)`, `Rate limited (429)`, `Access denied`, `JavaScript required`, `Source unavailable`, with the reason, the affected address and what a person can do. It is worked out at read time from the stored `_ats_detection` (company detail returns it as `job_source_status`: `access`, `vendor`, `candidate`), so older records are explained too and nothing stored is rewritten; it is never "no careers page" (every guess answered 404) and never "no open roles" (a page was read). A host that only refuses (two 403/401 with no page ever read) or throttles (one 429) is not asked again for the rest of the run, by detection or job discovery (`diagnostics.host_blocked`, shared through the run's log); the skipped addresses stay in the record (`pages[].skipped`, `blocked_hosts`) for review. Pages record `text_chars`, `js_shell` and `block_page`; vendor hints keep the full address (`vendor_hints(with_url=True)`). Naming a vendor (Paycor, TriNet Hire, ADP's other hosts, ...) is detection only: none is an ATS until an adapter retrieves and validates real jobs from a real answer, and the careers page's own "Careers"/"Join us" link is followed (`_candidate_subpages`). ADP Workforce Now (`ats/adp.py`, provider `adp`) is the one adapter added since: it was validated against a live public board, its `cid` names no company so it counts only when exactly one such board is linked from a page of the company's own (never guessed, never cited-only), and every opening carries the board address as a "Listing page" because no per-opening address could be confirmed. Paycor and TriNet Hire have no adapter: no real response could be read. Refusal pages record the service in front of the site (`pages[].protection`) and a blocked host its time (`blocked_hosts[].at`); the fetcher honours one short `Retry-After` once (`http.MAX_RETRY_AFTER_SECONDS`) and never retries a 403.
- Script-drawn pages and re-detection (`csg/js_render.py`, `csg/redetect.py`, `tests/test_js_render.py`, `tests/test_redetect.py`): a careers page that is nearly all script (`diagnostics.script_drawn`), or one that showed no board anywhere, is opened once in a headless browser when Playwright is installed (`RESEARCH_JS_RENDER`, default on only if importable; `pip install "Research_Agent[render]"`, `playwright install chromium`) and its rendered page is scanned and read exactly like the plain one (the same ownership checks; the page's address does not change; the addresses it called are read as links). Never a host that refused us, a robots.txt-disallowed path, a non-public address or a redirect off the company's site; all browser traffic goes through `csg/egress.py` (a loopback proxy that resolves once, refuses any non-public answer, including IPv4 inside IPv6 forms, and connects to the checked address; refusals come back as `REFUSED_HOST`; tests in `tests/test_egress.py`, image check `scripts/ci/worker_browser_smoke.py`; the ordinary httpx fetcher `csg/http.py` is NOT behind it and follows redirects without an address check); at most `js_render.MAX_RENDERS` per company; every outcome is in `_ats_detection.renders`, so "JavaScript required" says whether a browser ran. Tests never start one by accident (`conftest.py`); the real-browser tests, skipped without Chromium, start their own. `csg redetect-ats` re-reads the job sources of older companies (default scope: no record of what detection saw) over HTTP with no model/Hunter/search and APPENDS the result to `research_outcomes._ats_redetections` (`{"entries": [...]}`, newest 10, excluded from snapshot content); it never changes the ATS, hiring signal, scores, postings or contacts, and skips a company whose source refused us until a cool-down passes (72 h after 403/401, 1 h after 429; `source_access.COOLDOWN_HOURS`). `source_access` reads the newest of that and `_ats_detection`. `scripts/unknown_ats_audit.py` (read-only) puts every company with no confirmed job signal in one category with its way forward.
- ATS detection record (`csg/ats/diagnostics.py`, `tests/test_ats_detection_diagnostics.py`): one record in `research_outcomes["_ats_detection"]` runs from detection through job discovery (`pipeline._process_one` resumes the same log around `discover_jobs`). Every board check (`checked_verify`) stores the HTTP statuses it saw and one of `board` / `not_a_board` / `unreachable` / `error`; every board read (`checked_fetch`, step `fetch` and `*_fetch`) stores `read` / `empty` / `unreachable` / `error` with the opening count, so a refused read is never recorded as a board with no openings (it only records: what job discovery concludes is unchanged). Careers pages read are kept with status, size, script/frame hosts and `gh_jid`-style job-id parameters. Only a board someone pointed at (`careers_page`, `cited_lead`, `stored_board`) that failed on a throttle or outage (429/5xx) is asked once more; a 403 or network failure (0) is not, because the fetcher keeps those for an hour, and a board guessed from the name (`token_probe`) is never asked twice. Guessed boards that do not exist are counted per provider (`probes_not_a_board`), not listed. Evidence only: `verify`'s answer, what is recorded as `ats_provider`, ownership proof and counting are unchanged. `ats_candidate` (a guessed board that listed openings but is unproven, a cited address, or a board the company's pages link that could not be read or answered with a 4xx other than 404/410) is a label the company page shows as "Rippling (unconfirmed)" in the ATS-unknown chip; it is never an ATS, never counted, never scored, and a guess that listed nothing or a board that does not exist (404/410) is not a candidate. The record has no top-level `status`/`source_url`/`candidate` key so other readers of `research_outcomes` ignore it, and it is never a lead for the next run. Detection also follows `/job-postings`, `/open-roles`, `/jobs`-style pages after the older "open positions" names, reads the company's own jobs pages that research cited, and reads Rippling links under a language prefix. `tests/conftest.py` sets the retry pause to zero

**Outreach Agent** (`Outreach_Agent/schema.sql`):
- `prospects` — local snapshot of imported Research companies (`research_domain` is the join key, never a shared table)
- `campaigns`, `outreach_items` (stage: needs_review/pending/sent/waiting/replied/booked/not_interested/failed; `sender_email`), `outreach_events` (stage changes, send attempts)
- `conversation_settings`, `conversation_messages` — per-campaign Conversation Agent toggle; replies and drafts
- `followup_attempts`, `automation_state` — follow-up ledger and the DB-leased scheduler state
- `calendly_events` — synced Calendly bookings; `calendly_deleted_events` — tombstones so a booking deleted in the Dashboard is never re-created by sync/webhooks (migration 015)
- `draft_versions`, `learning_insights`, `learning_events` — Learning Agent
- `campaign_optimization_insights`, `optimization_recommendation_adoptions` — Optimization layer

Migrations are numbered in `migrations/NNN_*.sql` and tracked in git. Research has 001-019 (including both 006 files; 019 makes a run's Top-N `advancement` checkpoint write-once with a trigger on `agent_job_checkpoints` -- apply it before relying on the guarantee, the application also adopts a winner when it is refused; 014 adds `companies.business_category`; 015 adds `enqueue_resume_job`, the advisory-lock admission function for domain-scoped resume jobs -- the API falls back to its pre-015 reserve/arbitrate path when the function is absent, so code and schema can be applied in either order; 016 adds the Gemini RPM ceiling; 017 adds the append-only research snapshot and score-lineage tables behind `csg/snapshots.py`, where a score whose lineage cannot be recorded is never qualified or handed to Outreach; 018 adds a trigger on `scores` that copies an unrecorded score into the ledger before it is changed or deleted); 010 adds owner-fenced durable job checkpoints used by the independent `csg.worker` Cloud Run service. Outreach has 001-010, `014_sender_email.sql`, `015_calendly_deleted_events.sql` and the optional `014b_backfill_sender_email.sql` (only valid if every past send came from the single default account); 011-013 were folded into `schema.sql` and deleted. `schema.sql` in each agent is the full current schema and is safe to re-run on an existing project.

## Common issues & solutions

| Issue | Solution |
|-------|----------|
| "One or more agents unreachable" in Dashboard | Verify backend is running on :8000. Check CORS in `Server/app.py`. |
| Tests fail locally but pass in CI | Ensure `.venv/` is activated. Run `pip install -e .` in each agent directory (Server tests need `pip install -e Research_Agent -e Outreach_Agent -e Server`). |
| Every Dashboard request returns 401/503 | 503 = `DASHBOARD_PASSWORD` not set on the server; 401 = wrong/expired token (log in again). |
| TypeScript errors in Dashboard | Run `npx tsc -b --noEmit` to see full error list. |
| Every Dashboard test file fails with `Cannot read properties of undefined (reading 'config')` | Windows only: the shell's working directory is spelled with a lower-case drive letter (`c:\dev\...`), so Vitest loads its runtime twice. Start the run from `C:\dev\...` (`vite.config.ts` warns when it detects this). Nothing in the tests or the app is wrong. |
| Database auth errors | Check `.env` has correct Supabase URL + service-role key for that agent. |
| Email not sending | Verify SMTP credentials in `.env`. Test with a mail client if unsure. |
| Discovery quota exhausted | Configure fallback keys: `GEMINI_API_KEY_2=...`. System auto-falls back to Tavily+Groq if all Gemini keys exhaust. |

## Editing this file

**Do not** remove this CLAUDE.md file. It helps Claude Code understand the project structure and make smarter decisions about edits, refactoring, and new work. Keep it up-to-date when:
- Adding a new agent
- Changing the database schema
- Restructuring the codebase
- Adding new deployment patterns

Coordinate with the project lead before major changes.
