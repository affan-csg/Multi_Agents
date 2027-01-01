# CSG Research/ICP Agent

Autonomously finds and ranks US tech companies as staffing prospects.

**You pick a geographic region. That is the only input.** The agent discovers
companies in that region on its own, researches each one (size, revenue,
funding), detects which applicant-tracking system (ATS) it uses, pulls its open
requisitions, and scores it against an Ideal Customer Profile embedded in
[config/icp.yaml](config/icp.yaml). It can then add an LLM-written pain summary
and recruiting contacts.

You never supply company names, domains, size bands, financial thresholds, or
priority rules — those live in the ICP config and apply to every run.

```
Region ─► Discovery ─► Research ─► ATS + jobs ─► Score ─► Tier A/B/C
                                                              │
                                          Tier A/B ─► Qualify ─► Contacts ─► Outreach Agent hand-off
```

See [WORKFLOW.md](WORKFLOW.md) for how the pipeline works end to end.

## Stack

- **Backend**: Python (FastAPI + Typer CLI), talking to Supabase (Postgres)
  over PostgREST via `httpx` — see [src/csg/db.py](src/csg/db.py).
- **Frontend**: none of its own — its web UI lives in the shared
  [Dashboard](../Dashboard) app alongside every other agent. See
  **Web app** below.
- **Data**: a single Supabase project. Schema lives in
  [schema.sql](schema.sql) — run it once in the Supabase SQL editor to
  provision a new project.

## Setup

1. **Python deps** (requires Python ≥3.11):
   ```
   pip install -e .
   ```
2. **Environment**: copy `.env.example` to `.env` and fill in:
   - `RESEARCH_SUPABASE_URL` / `RESEARCH_SUPABASE_SERVICE_KEY` — required for everything.
   - `GEMINI_API_KEY` — **required for `csg discover`** (company discovery and
     firmographic research). Also used by `csg qualify`.
    Additional `GEMINI_API_KEY_n` values may be configured, but quota errors
    pause the shared queue rather than switching provider or rotating keys.
     Note grounded search (what discovery uses to find real companies) has
     its own, much tighter free-tier daily quota than plain text generation —
     a key that answers a simple prompt fine can still be out of grounded-search
     quota.
   - `GEMINI_QUEUE_START_RPM` — optional initial shared request rate (default
     `0.5` RPM); successful calls gradually raise it and rate-limit responses
     lower it. The limit is coordinated across API and worker instances.
   - `HUNTER_API_KEY` — only needed for `csg contacts` (contact discovery).
     Every saved contact has an email address (Hunter entries without one are
     discarded at parse time), though not necessarily a verified one; LinkedIn is carried
     through when Hunter finds it but is never required. A company becomes
     `outreach_ready` once it has one email contact — see
     [models.Prospect.compute_outreach_flags](src/csg/models.py).
   - `OUTREACH_API_BASE` — optional. When set, every run started from the
     API/Dashboard automatically hands its Tier A/B companies off to the
     Outreach Agent after qualify + contacts finish (see **Outreach hand-off**
     below). Unset means this step is skipped entirely; nothing else about a
     run changes.
3. **Database**: paste [schema.sql](schema.sql) into the Supabase SQL editor.
   It is safe on both a fresh and an existing project — the `CREATE TABLE`
   statements are skipped when tables already exist, and the `ALTER TABLE`
   block at the bottom adds any columns a pre-existing database is missing.
   [migrations/001_autonomous_discovery.sql](migrations/001_autonomous_discovery.sql)
   contains just that upgrade, if you prefer to run it on its own.

## Running it

**CLI:**
```
csg discover                                # autonomous run against the ICP's active region
csg discover "East Coast"                   # ...or name a region explicitly
csg discover --auto-qualify-top 5           # ...and qualify + find contacts for whichever of the top 5 are Tier A/B
csg report --run <run_id>                   # ranked prospect table
csg show <domain>                           # full scoring breakdown for one company
csg qualify --run <run_id>                  # LLM pain summary + angle (costs tokens)
csg contacts --run <run_id>                 # HR contact discovery via Hunter.io (costs quota)
csg export --run <run_id>                   # re-export CSV/JSONL
csg suppress <domain>                       # never process this domain (existing client / DNC)
csg dedupe-report                           # read-only: list stored companies that look like duplicates
csg re-research                             # dry run: which companies need research, and its call cost
csg re-research --execute --limit 5         # spend calls on the first 5 planned companies (asks first)
```

**A qualification attempt is never silently dropped on failure.** Every
`csg qualify` domain (automatic or by hand) records its outcome —
`succeeded` or `failed`, with a reason — in the `qualification_attempts`
table, separate from the success-only `qualifications` table. A company
whose LLM call errored out shows as **qualification failed**, not
identical to "never attempted": the Company Detail page and the Outreach
Prospects page both show this state explicitly (with the failure reason and
attempt count), and `GET /runs/{run_id}/qualify/failed` +
`POST /runs/{run_id}/qualify/retry-failed` (surfaced in the Dashboard as a
banner on the Companies page) let you retry just the domains that actually
failed, without re-qualifying everything else in the run. See
[WORKFLOW.md](WORKFLOW.md#4-qualify--srccsgqualifypy-costs-tokens) for the
full mechanics.

**The CLI and the API/Dashboard behave differently on purpose here.** A plain
`csg discover` with no flag spends nothing beyond discovery + scoring —
qualify/contacts stay explicit, opt-in steps (`--auto-qualify-top N`, behind
a cost confirmation you can skip with `--yes`) or run by hand afterwards
(`csg qualify`, `csg contacts`). This is deliberate: a person running raw
commands should consciously choose to spend Hunter.io/LLM quota.

**`POST /discover` (what the Dashboard's "Start research" uses) is
automatic — no flag needed.** Every run there qualifies + finds contacts for
every Tier A/B company it scores, capped at `icp.yaml`'s
`outreach.auto_qualify_top_n` (default 25, ranked by score) so one big run
can't silently exhaust Hunter's 25-searches/month free tier in a single shot.
A Tier C/D company is still discovered, scored, and shown — just never
qualified or contact-searched. Passing an explicit `auto_qualify_top` on the
request overrides the configured cap with that number instead — including
`auto_qualify_top: 0` to skip qualify/contacts (and therefore the Outreach
hand-off, since it only fires after qualify/contacts actually ran) entirely
for that one run, which the Dashboard's "Top N" field does when set to 0.

If `OUTREACH_API_BASE` is set, the automatic path goes one step further: once
qualify + contacts finish, the same Tier A/B companies are handed off to the
Outreach Agent — imported as prospects and drafted into a campaign. See
**Outreach hand-off** below; this never sends anything, and never happens on
the CLI path.

**Web app**: this agent has no frontend of its own — its pages (Runs,
Companies, Company Detail, Saved, Contacts, Analytics, Settings — plus Excel and
PDF-report downloads per run) live in the
shared [Dashboard](../Dashboard) app alongside every other agent. This
backend is normally run together with the Outreach Agent through the
[Server](../Server) single-port composition layer, reachable at
`http://127.0.0.1:8000/research` — see [Server/README.md](../Server/README.md)
for setup and the run command. This section covers running it **standalone**
instead, on its own port, e.g. for isolated debugging:

```
# Terminal 1 -- this backend, http://127.0.0.1:8000 (run from this directory)
python -m uvicorn csg.api:app --app-dir src --reload --port 8000

# Terminal 2 -- the Dashboard frontend, http://127.0.0.1:5173
cd ../Dashboard
npm install
npm run dev
```

Use `python -m uvicorn ...` rather than the bare `uvicorn` command — on
Windows, a venv's `uvicorn.exe` launcher hardcodes an absolute path to
`python.exe` at creation time, so if the venv folder is ever moved or
renamed after `pip install`, the launcher breaks with `Fatal error in
launcher: Unable to create process...` even though the venv itself is fine.
`python -m uvicorn` sidesteps that by invoking uvicorn as a module through
the (correct, currently-running) `python.exe` you already have activated,
instead of through the stale launcher script.

Also note: on Windows PowerShell (not pwsh/PowerShell 7), `&&` is not a
valid command separator — run each command on its own line, or use `;`, not
`&&`, if you want to chain them.

Leave the backend running in its own terminal; the Dashboard proxies
nothing — it calls `VITE_API_URL` + `/research` directly (see Dashboard's
`.env.example`), so the backend must be up. A standalone Research process
serves its routes at the root (no `/research` prefix), has no dashboard
password auth, and so can't be used by the Dashboard without a proxy that
adds the prefix — use the single-port server for normal Dashboard work.

The Research runs page is a region picker and a Start button — the embedded ICP
does the rest. You can optionally name a run (e.g. "Georgia Q4") so it's easy to find later —
see below.

## Naming and scoping runs

Every run can be given a `label` when it's started (the "Name this research"
field in the UI, or the `label` field on `POST /discover`). Once named, the
frontend's Research selector (shown at the top of Companies, Saved lists,
Contacts, and Analytics) lets you switch between runs by name, or pick "All
research" to see data aggregated across every run.

Every run-scoped API route follows the same shape:
`/runs/{run_id}/...`, where `run_id` is either a real run's id or the literal
string `all`. This covers companies, saved lists, contacts, suppression,
analytics, and the qualify/contacts actions — see
[WORKFLOW.md](WORKFLOW.md#storage--supabase-postgres-via-postgrest) for how
`all` is resolved for tables (saved/contacts/suppression) that don't have
their own `run_id` column.

## Resuming a stalled run

If Gemini is unavailable, the job is preserved and either delayed for a
transient rate limit or marked `quota_blocked` for daily/monthly exhaustion.
Inspect the shared controller at `GET /gemini-queue`; resume blocked work with
`POST /gemini-queue/resume` or `POST /jobs/{job_id}/resume` after reviewing
quota reset status. A stalled run can still be resumed for only its incomplete
domains (no re-discovery). See
[WORKFLOW.md](WORKFLOW.md#resuming--discoverresume_stalled) for the mechanics.

## Company Research Dossier and safe re-research

Every company detail response carries a compact `research_dossier`, and the
full dossier is available read-only at
`GET /runs/{run_id}/companies/{domain}/dossier` (pass `run_id=all` to resolve
the latest scored run). It assembles six sections — overview, operations,
leadership, financials, hiring, quality — from already-stored research only:
each fact keeps its source URL, excerpt and source tier, unavailable and
rejected fields carry their reason, conflicts and superseded values stay
visible, and completeness counts come from the persisted outcome summary.
The Dashboard's Company Detail page renders the same structure.

`csg re-research` plans a targeted repair pass without spending anything. It
reads stored state, explains per company why research is needed (older request
model, incomplete or failed research, unresolved applicable gaps), estimates
the call cost, honours a total `--max-calls` budget, and skips companies
researched within `--min-age-hours`. Nothing runs unless `--execute` is passed
and the printed plan is confirmed (or `--yes`); each company is saved on its
own so one failure cannot lose the others. A field already asked in a completed
gap call is never paid for twice.

## Outreach hand-off

Set `OUTREACH_API_BASE` (`.env`, e.g. `http://127.0.0.1:8000/outreach` when
running through the [single-port server](../Server), or
`http://127.0.0.1:8001` when running Outreach standalone) to automatically
connect a run's results to the [Outreach Agent](../Outreach_Agent).
When it's set, every run started via `POST /discover` (the Dashboard) does
this automatically once qualify + contacts finish for the run's Tier A/B
companies:

1. **Import** — the run's selected companies are pulled into Outreach's local
   `prospects` cache (`POST /import` on Outreach's API, polled to
   completion). A company with no usable contact email is imported too and
   waits in Outreach's Manual Review as **Contact needed** (see "No contact,
   no problem" above).
2. **Draft a campaign** — `POST /campaigns` on Outreach drafts a personalized
   message for each imported company.

**This never sends anything.** Every drafted item lands in `needs_review`
(Manual Review), whatever its address, research or draft; only a person's
approval moves it to `pending`, and a person still clicks Send.

**No contact, no problem.** A company with no usable address (missing, `invalid` or `disposable`) is
handed to Outreach like any other selected company: research, score, tier, qualification and selection never depend
on Hunter finding an email. It shows as **Contact needed** (`needs_contact` in the run's stats and company list,
`awaiting_contact` in `stats.outreach`, a `no_contact_email` note on its hand-off) and waits in Outreach's Manual
Review, where a person adds the contact and writes the email by hand (Outreach README, "Who can be emailed").
Contact discovery widens from senior HR to any senior person
to anyone (up to three Hunter searches for a company it cannot answer), and
**Find contacts** on the company page retries that one company. Hunter's free tier is 25 searches a
month, so a company whose every step already ran in the last 30 days and left no usable address
(`contacts.completed_lookup`, read from the `api_usage` rows each Hunter call writes) is not searched again
unless **Find contacts** is forced; what the earlier steps returned is stored even if a later step fails,
and the job's result reports `hunter_searches` (requests made) and `recently_searched` (companies skipped).

**Filling Top N places (manual, optional).** A company with no contact no longer leaves a place empty: a Top 10
hands Outreach ten, three of them waiting for a contact. If a person would rather work further down the ranking, the
Companies page still offers **Review replacements** (`GET /runs/{id}/advancement/refill`, read-only): the
next-ranked Tier A/B companies of the same run, one per empty place, each with its rank, score, and what it could
cost -- no Hunter search when an email is already stored, otherwise up to three -- beside the searches this month
has used (`HUNTER_MONTHLY_SEARCHES`, default 25, counted from `api_usage`). A company already searched in full in
the last 30 days with nothing usable, or on the suppression list, is passed over and said so. **Confirm** is
refused (`POST` of the same path) unless it carries an `approved_searches` that covers the most the chosen
companies could spend and the month has that many left; only then are they added and a contact job started for
those that need one. Nothing is added, searched or qualified automatically, and Gemini is not called (qualify
them from the Companies page if wanted). The addition is its own append-only record (`advancement_refill`
checkpoint, one per confirmation, with who was replaced, the candidates and the approved searches): the run's
recorded selection (`advancement`, write-once) and the companies it left out are untouched, and the selection
every stage reads -- the Outreach import, the company page, the exports -- is the two together
(`handoff.advancement` / `selection_state`; the recorded list alone is `recorded_domains` in `GET
/runs/{id}/advancement`). It applies to a count selection only: a run that selected "All Tier A" has no Top N to
refill, and a lower tier is never added in its place. An added company that has been searched in full and still
has no usable email gives its place back, so a person can choose another; no place is ever filled twice.

Unset `OUTREACH_API_BASE` (the default) and nothing changes about how a
research run behaves — the hand-off is skipped, not attempted-and-failed.

**Every selected company reaches the campaign, or the hand-off says it didn't.**
The hand-off first resolves the run's **one** campaign: if the run already has a
campaign it asks Outreach which one (`OutreachClient.run_campaign_id` →
`GET /runs/{id}/campaign`, the campaign tagged with the run that holds the most of
its cards) and reconciles **that** one — so a manual "New campaign" made for the
run (which uses a different, name-based id) is never left behind and a second
campaign is never minted under the deterministic id, which would split the run's
cards across two. Only a run with no campaign yet (the ordinary first hand-off)
falls back to the deterministic `_handoff_campaign_id`. It then imports every
selected company (selection + any refill + any Tier C additions) **straight into
that campaign** in a single idempotent Outreach job that imports and cards in one
pass. Because a slow or briefly-unreachable Research can leave some companies'
detail fetches failing, the import runs in a **bounded retry loop** that re-asks
only for whatever is still missing (`RESEARCH_HANDOFF_IMPORT_ATTEMPTS`, default 3),
and then **reconciles**: it compares what the run selected against the cards that
are actually in the campaign now. The hand-off is reported `complete` only when
every selected company is carded; otherwise it is `incomplete` — never a silent
success. `stats.outreach` carries `status` (`complete`/`incomplete`), `selected`,
`carded`, `missing` (selected but not carded and not a fetch failure),
`fetch_failed` (couldn't be read from Research this pass, with `retryable`),
`imported`, `item_count` and the deterministic `campaign_id`. An `incomplete`
hand-off leaves its checkpoint open, so a resumed job (and the next discovery pass)
finishes it; both the import and the carding are idempotent, so re-running only
brings in what is missing and never duplicates a card, a prospect or a campaign.

A hand-off *failure* (Outreach unreachable, a timeout, a 5xx, ...) is recorded on
the run's result but never fails the research run itself, which already succeeded
before this step runs: the job finishes `done` and `stats.outreach` says how far
the hand-off got —
`{"status": "incomplete", "stage": "campaign" | "import", "error": ..., "retryable": ...}`.
A failure at the `campaign` stage (creating the campaign) is
`campaign_status: "unconfirmed"` when retryable (a timeout does not mean nothing
happened: `POST /campaigns` drafts synchronously and Outreach keeps going after the
caller stops waiting) and `"failed"` when not; the deterministic `campaign_id` is
included so it can be looked up in Outreach. A retryable failure leaves the hand-off
checkpoint open, so resuming the job asks again (the import and the campaign id are
idempotent). Because drafting takes about ten seconds per prospect, the import job
is polled up to `OUTREACH_IMPORT_TIMEOUT_SECONDS` (default 300) and `POST /campaigns`
waits up to `OUTREACH_CAMPAIGN_TIMEOUT_SECONDS` (default 300), instead of the 30
seconds every other call gets.

**Completing a partial hand-off by hand.** For a run whose hand-off reached Outreach
only partly (reported `incomplete`, or a historical run from before this fix), run:

```bash
csg complete-handoff RUN_ID
```

It reads the run's recorded selection, imports and cards whatever is still missing
in the run's campaign — the one the run is already using (a manual "New campaign"
included), resolved the same way as the automatic hand-off, so recovery never
targets an empty deterministic twin and duplicates cards into the wrong campaign —
using the same idempotent import+card+reconcile loop, and reports
`complete`/`incomplete` with the carded and
missing companies, exiting non-zero while anything is still missing. It never
re-researches, re-scores, re-qualifies or searches contacts, never approves and
never sends; a company already carded is left exactly as it is. Safe to run as many
times as needed. Needs `OUTREACH_API_BASE` set and the run's selection on record.

The hand-off fires any time qualify + contacts actually ran for Tier A/B
companies — the Dashboard's automatic path, **and** the CLI's
`csg discover --auto-qualify-top N` after its cost confirmation. Only the
*qualify/contacts* step differs in how it's triggered (automatic vs.
explicit opt-in) between the two; once it runs, the Outreach hand-off follows
the same way on either path.

### Tier C

The run form's Top-N choices are a count, **All Tier A**, **All Tier A + B** and **All Tier A + B + C**
(`auto_qualify_tiers`: `A`, `AB`, `ABC`; never together with a count). `ABC` is the only choice that selects Tier C: qualification and the
Outreach hand-off are then told to include it. Outreach admits Tier A, B and C (`selection.min_score: 34`, because Tier C starts at 35)
and never Tier D, whatever the request names or the score is.

A run that selected Tier A/B only (or a count) can add its Tier C companies afterwards, with no rerun and no rescoring:

```
csg extend-tier-c RUN_ID                       # dry run: who would be added (default, writes nothing)
csg extend-tier-c RUN_ID --apply [--domains a.com,b.com] [--no-process]   # --no-process records only
csg exclude-tier-c RUN_ID --domains a.com --reason "..." [--apply]   # keep a company out of every later addition
csg process-tier-c RUN_ID [--apply] [--max-searches N]            # qualify + Hunter search the advanced Tier C companies (--all-runs for every run)
```

`extend-tier-c --apply` writes one append-only record per exact set of companies (`advancement_tier_c`), so repeating it is safe and
the run's write-once `advancement` selection is never edited. Unless `--no-process` is given, `--apply` then goes on to `process-tier-c`, which spends
Gemini and Hunter credits: always read the dry run first. `process-tier-c` runs the
existing qualification and the existing Hunter search for the advanced Tier C companies that still need them, best score first, never past
Hunter's remaining credits, then asks Outreach to refresh their cards; nothing is approved or sent. See CLAUDE.md, rule 10, for the exact rules.

## Job sources that cannot be read, and how they are recovered

A company whose job sources could not be read says so instead of "ATS unknown": **Blocked (403)**,
**Rate limited (429)**, **Access denied**, **JavaScript required** or **Source unavailable**, with the
reason, the affected address, the service behind the refusal when its page names one (Cloudflare,
Akamai, ...) and when it may be asked again. It is worked out when the company is shown, from the stored
detection record (`GET /companies/{domain}` returns `job_source_status`), and is never "no careers page"
or "no open roles". What recovers a source, in the order it is tried and never beyond it:

- **Safe retries.** A host that throttles (429) or is briefly unavailable (503) and sends a short
  `Retry-After` is asked once more after that wait (`http.MAX_RETRY_AFTER_SECONDS`); a longer or missing wait
  is the answer. A host that refuses (403/401) twice without ever serving a page, or throttles once, is not
  asked again for the rest of the run, by detection or by job discovery; the addresses stay in the record
  for review. Nothing tries another way past a refusal.
- **ADP Workforce Now** (`ats/adp.py`) is read: a board the company's own careers page links
  (`workforcenow.adp.com/.../recruitment.html?cid=...`) is read from the public JSON the page itself calls.
  Confirmed against a live public board; the opening's own page address could not be confirmed, so every
  opening carries the board address and is shown as a listing. A `cid` names no company: it counts only when
  one page of the company's own links exactly one board. **Paycor Recruiting and TriNet Hire are still only
  named** ("not supported"): no real response from either could be read, so no reader was built.
- **Pinpoint, ApplicantPro and Paylocity** are read from a board link a page carries (never guessed): Pinpoint's
  public `postings.json`; ApplicantPro's sitemap plus each job page's structured data (at most 60 pages, more is
  shown as incomplete); Paylocity's board page. A Paylocity address is an opaque company id, so a page linking
  two different ones attributes neither.
- **Script-drawn pages** (`js_render.py`, optional, `pip install "Research_Agent[render]"` +
  `playwright install chromium`, `RESEARCH_JS_RENDER`): a careers page that is nearly all script, or a careers
  page that showed no board anywhere, is opened once in a headless browser and read like any other page
  (same links, same ownership checks, at most 3 per company). Never a host that has refused us, a page
  robots.txt disallows, a bare IP or internal name, or a redirect to another site. Every connection the browser
  makes, each redirect hop and every script or data call included, goes through `egress.py`, a proxy on
  127.0.0.1 that resolves the name once, refuses any non-public answer and connects to the address it checked.
  The ordinary page fetcher (`http.py`, httpx) is not behind this proxy: it follows redirects without checking
  the address they resolve to. Without a browser the page stays "JavaScript required" and the record says no
  browser ran.
- **Older companies** with no record of why they have no ATS: `csg redetect-ats` (dry run by default; `--run`,
  `--domain`, `--scope`, `--limit`, `--apply`) reads their sources again with plain HTTP, no model and no
  Hunter, and **appends** the result to `research_outcomes._ats_redetections` (the newest 10 are kept). The
  ATS, hiring signal, scores, postings and contacts are not touched. A company whose source refused us
  recently is skipped until a cool-down passes (72 h after a 403/401, 1 h after a 429); there is no override.
  `python scripts/unknown_ats_audit.py` (read only) lists every company with no confirmed job signal in one
  category with its way forward.

## Config

[config/icp.yaml](config/icp.yaml) is the single source of truth for what the
agent looks for. Editing it changes discovery, scoring, and tiering together —
no code changes:

- `geo.search_regions` — the regions you can target, and which one is active
  by default. **The only thing chosen per run.**
- `size` — the headcount sweet band (a scoring signal, never a disqualifier).
- `financials` — the `$10M+` revenue target and how revenue/funding score.
- `practice_areas` — CSG's ten practice areas as keyword patterns, each
  weighted so AI/ML and MLOps count for more than generic software roles.
- `unrelated_roles` — titles that share words with those patterns but are other work
  (civil, mechanical, electrical, manufacturing and hardware engineering, trades). They
  count as no technical role; a title that names software, data, cloud, IT or the like
  always keeps its label. Remove the block and nothing is left out.
- `disqualifiers` — competitors and agencies that are hard-excluded.
- `weights` — the six scoring dimensions. **Must total 100** (enforced at load).
- `tiers` — the A/B/C score cutoffs.
- `outreach.auto_qualify_top_n` — the per-run cap on how many Tier A/B
  companies get automatically qualified + contacted (and, if configured,
  handed off to Outreach) — see **Outreach hand-off** above. Default 25.

Discovery search queries are generated from these values, so the ICP never
drifts out of sync with what the agent actually searches for.

## Tests

```
pytest
```

About 4,000 tests that run offline (about 150 more need a real Postgres and are skipped), no network and no LLM
calls (HTTP boundaries are mocked with `httpx.MockTransport` or a fake
fetcher/DB, not real calls) — the deterministic core and every provider
integration is fully covered:

- [test_scoring.py](tests/test_scoring.py) — scoring, tiering, financial
  strength, and the missing-data policy, including that a company whose job
  discovery was fully exhausted (`hiring_signal="unknown"`) is never scored
  as a confirmed-empty ATS board (`hiring_signal="confirmed"`) on the Hiring
  Need dimension — see [src/csg/scoring.py](src/csg/scoring.py)'s module
  docstring and [src/csg/models.py](src/csg/models.py)'s `HiringSignal`.
- [test_qualify.py](tests/test_qualify.py) — the `csg qualify` LLM prompt
  context, including that `hiring_signal` is always included (defaulting to
  `"unknown"` if absent) so the qualification LLM never asserts a company
  isn't hiring based on a data gap rather than a confirmed empty board.
- [test_delivery.py](tests/test_delivery.py) — US/LATAM/Pakistan delivery-fit
  classification.
- [test_regions.py](tests/test_regions.py) — region resolution and
  ICP-generated discovery prompts.
- [test_db_roundtrip.py](tests/test_db_roundtrip.py) — every model field
  survives a write/read cycle (uses an in-memory fake PostgREST), plus a
  structural audit that fails the moment a new model field is left out of
  the persistence or export path.
- [test_export.py](tests/test_export.py) — the CSV and JSONL handoff
  contracts, including the `outreach_ready`/`has_linkedin_contact` flags and
  that `hiring_signal`/`job_discovery_method` survive into both the CSV and
  the `Prospect` JSONL handed to the Outreach Agent.
- [test_contacts.py](tests/test_contacts.py) — Hunter.io response parsing;
  locks in that every saved contact has a verified email.
- [test_gemini_keys.py](tests/test_gemini_keys.py) — multi-key failover:
  daily-quota detection against real captured error shapes, key rotation
  order, and the distinction between a per-minute limit (retry same key)
  and daily exhaustion (rotate to the next key). Also covers the IPv4 pinning
  and connection-error detection that routes around broken IPv6 paths to
  Google's servers on affected networks.
- [test_ats_detect.py](tests/test_ats_detect.py) — `ats.detect()`'s full
  three-pronged strategy: careers-page board links, following a landing page
  one hop to a listing subpage, the careers-subdomain fallback, and ordering
  between all three.
- [test_workday.py](tests/test_workday.py), [test_smartrecruiters.py](tests/test_smartrecruiters.py),
  [test_workable.py](tests/test_workable.py), [test_bamboohr.py](tests/test_bamboohr.py) —
  per-provider `verify()`/`fetch()` parsing, including each provider's
  specific false-positive/false-negative trap (e.g. SmartRecruiters'
  API returning 200 for any token, real or not — see
  [src/csg/ats/smartrecruiters.py](src/csg/ats/smartrecruiters.py)).
- [test_discover_handoff.py](tests/test_discover_handoff.py) — the automatic
  Tier A/B selection/cap logic and the Outreach hand-off's call sequence
  (create campaign → import-and-card into it → reconcile, with bounded retries),
  including that a hand-off is reported `incomplete` (never a silent success)
  while any selected company is still missing from the campaign, that a retry
  brings in only what is missing, and that a hand-off failure never fails the
  research run.
- [test_complete_handoff_cli.py](tests/test_complete_handoff_cli.py) — the
  `csg complete-handoff RUN_ID` recovery command: reading the run's full advanced
  set, choosing the tier mode, and exiting non-zero while anything is still missing.
- [test_outreach_client.py](tests/test_outreach_client.py) — `OutreachClient`
  against a mocked HTTP transport: job polling, timeouts, and error surfacing.
- [test_db_qualification_attempts.py](tests/test_db_qualification_attempts.py) —
  round-trip tests for the `qualification_attempts` ledger: attempt-count
  increments across repeated failures, a later success overwriting a stale
  failure's status, and run-scoped/status-filtered reads
  (`get_qualification_attempts`, `get_failed_qualifications`).
- [test_qualify_run.py](tests/test_qualify_run.py) — `qualify_run` end to
  end against a fake backend/DB: a success persists to both
  `qualifications` and `qualification_attempts`; a failure persists as
  `failed` instead of being dropped; partial failure across several
  companies leaves each one's own correct status; `retry_failed_run` only
  re-qualifies domains whose latest attempt failed (never a domain that's
  never been tried or already succeeded) and is a no-op that never touches
  the LLM backend when nothing has failed; and `_complete_with_retry`'s
  existing backoff recovers from a transient error, gives up after
  `MAX_RETRIES`, and never retries a permanent one.
- [test_api_qualify.py](tests/test_api_qualify.py) — the qualify HTTP
  surface: `POST /qualify`'s `domains` restriction (the fix for a single
  company's "Qualify with AI" button previously widening to the whole
  pending set), `GET /qualify/failed`, `POST /qualify/retry-failed`, and
  `company_detail`'s `qualification_attempt` field.
- [test_dedupe.py](tests/test_dedupe.py) — global company de-duplication
  (22 tests): domain/name normalization variants, existing-company lookup,
  atomic claim-company (race-safe insert), end-to-end discovery with
  existing/new/deleted company scenarios, concurrent runs, and the
  complete flow: existing companies are matched but not inserted/scored/
  handed to Outreach as duplicates, deletion is preserved, and re-running
  the same run ID is idempotent.

There is still no automated end-to-end test: a real run makes live HTTP calls
to career sites and the Gemini API. See [WORKFLOW.md](WORKFLOW.md) for what a
full run touches before wiring one up, and the **Known limitations** section
below for the current live-run status.

## Global company de-duplication

Discovery asks for **new** companies. Before anything is researched, every
candidate Gemini returns is judged against the companies already stored, and the
run keeps searching (several rounds, each with a different focus) until it has
found the requested number of eligible companies, or the region is exhausted. A
short result is reported, not treated as a failure.

**Identity.** The normalized domain is the identity (scheme, `www.`, port, path,
case and trailing dot are ignored; see [src/csg/dedupe.py](src/csg/dedupe.py)).
A domain a company is proven to own (a redirect its new site confirms, stored in
`research_outcomes._identity.aliases`) is the same identity, and stored companies
that are aliases of each other are one company. A company name is only a
fallback: it is honored when the normalized name is at least 5 characters, the
name belongs to one company, and that company was not found by another region and
is not known to be in another state or outside the US (a same-named company
elsewhere is a different company). The `companies.domain` primary key and the atomic
`claim_company` insert are unchanged, so concurrent jobs can never create two
rows for one domain.

**What is left out before research** (one classifier, [discovery/exclusion.py](src/csg/discovery/exclusion.py),
used both while searching and again after, to catch a company another job saved
in the meantime):

| A candidate matches a stored company that is... | Result |
|---|---|
| scored under this same run id, named for this run on the saved company (`research_outcomes._run_claims`; no job needed), or already researched by this run's job (an `enrich:` checkpoint) | kept (a resume or re-run of the run; a worker that stopped before scoring loses nothing) |
| qualified in any run, suppressed, or disqualified | left out, in every state (disqualified by a region that does not cover its state, only for the openings of that day: free for its own region, which reads them again) |
| in a state this run covers (qualified or not) | left out: `researched_in_state` |
| in a state this run covers, but only ever found by a region that does not cover that state, so never considered at home | eligible; stored research is reused |
| of no known state, and this same region's search already surfaced it | left out: `same_search_unlocated` |
| found by this run's own region, wherever its headquarters is (another state, outside the US) | left out: `researched_in_region` |
| found by another region, with a headquarters outside this run's states | left out: `out_of_region` (its site is read again first when the stored headquarters is over a year old or low-confidence, and one over a year old is also looked up) |
| of no known state, found under another region (or none) | eligible again; counted as `unlocated_matches` |

A region is never researched twice for one company, whatever its headquarters
turned out to be; the region its headquarters is in may still take it, with its
stored research. When it does, the company's stored region becomes that region, so
the next run there sees it as already researched. A company with no stored region
claims nothing: only its stated state can exclude it.

**Headquarters are checked before research** ([hq_screen.py](src/csg/hq_screen.py)).
Discovery asks for companies *headquartered* in the region and for each one's
headquarters. That answer is not proof, so the company's own site is then read
(home page and up to four contact, about or legal pages; robots-respecting, no
model, no cost):

| What is found | Result |
|---|---|
| the site says its headquarters is in the region | kept, researched first |
| the site says its headquarters is elsewhere | left out: `out_of_region`, with the page and sentence in `left_out_by_location` |
| the site shows an address elsewhere that matches the headquarters the search named, and none in the region | left out: `out_of_region` |
| nothing settles it, or the site cannot be read | looked up before any research |

**The look-up** ([hq_lookup.py](src/csg/hq_lookup.py)) costs a fraction of a cent: one
Serper search ($0.001), then one Exa search ($0.007) only if that settles nothing
(both only when `RESEARCH_SEARCH_PROVIDER` lets research use them). The returned
sentences are read by code; a source counts only when it can be tied to this company's
web address or full name, and publishers that disagree settle nothing. Companies
neither could answer for are put to Google ten at a time. Only as many are looked up as
the target still needs. In the usage log these requests have the stage `hq_check`.

| After the look-up | Result |
|---|---|
| a source places the headquarters in the region | kept |
| sources place it elsewhere | left out: `out_of_region`, with the source and sentence (one directory alone does not outweigh an address in the region on the company's own site) |
| still unsettled; discovery named a headquarters in the region, or the only address on its site is there, and nothing points elsewhere | kept |
| still unsettled, anything else | left out: `headquarters_unconfirmed`; nothing is stored, so a later run may find it again |

With `RESEARCH_DISCOVERY_PROVIDER=serper` (off by default) plain Serper searches find the companies instead of Google
Search. Such a company needs its own word or two publishers for its headquarters; the place named beside it in a
search result is not enough. See [docs/serper_discovery.md](docs/serper_discovery.md).

A company left out does not use up the requested number: searching goes on until
others fill it, and a round that brought only companies from elsewhere does not count
as the region running out (`RESEARCH_DISCOVERY_MAX_ROUNDS` still ends it).

**One that only research places outside is replaced too.** It is saved and scored with
its research for its own region, marked for this run, listed in
`outside_after_research`, and not counted. The same search then goes on for the number
still missing: first the companies it had left over (V2, no new search), then the
rounds it has not used. Only the new companies are researched, and the same is done
again if one of them is outside too, or turns out to be a company already held. The run
ends short only when the search stops for one of its usual reasons, or at the spending
limit. Every step is saved, so a restart repeats no search and no research. A resume of
stalled companies (`resume_stalled`) marks but does not replace.

An office in the region is not a headquarters there. A region with no
configured states excludes nobody. `RESEARCH_DISCOVERY_CHECK_HQ=false` turns off both
the site check and the look-up.

**A company CSG could not sell to is left out before anything is paid for it**
([fit_screen.py](src/csg/fit_screen.py), free). Industry alone never decides, because
insurers, carriers and manufacturers hire software people too. A company is left out when
its own front page, its LinkedIn page or the search says its business is not technology
**and** its openings could not bring it to Tier C whatever research found, or none can be
confirmed; when its job pages could not be read, only if its own page and the search or
LinkedIn both say so. One found by plain searches is also left out when its front page says it is an
IT services firm. The run names them with the reason (`left_out_by_fit`, counted as
`unsuitable`), other companies take their places, and nothing is stored, so a later run may
find them again. It is on when Serper finds the companies and off otherwise;
`RESEARCH_DISCOVERY_CHECK_FIT=true` or `false` decides either way.

**Reused research is refreshed only where it is out of date**
([refresh.py](src/csg/refresh.py)). Each accepted value has an age limit (who and
where the company is: 365 days; news and hiring plans: 90; the rest: 180). Only
values past it are asked for again; a value the new answer does not confirm, or a
failed request, keeps what was stored. Openings are read fresh on every run.

A company left out of an earlier run for its location also missed that run's last
search (V2). The run that covers its headquarters buys that one search, for the
required fields still owed and nothing else: a required value that is absent or was
refused, a scoring or hiring input held only on the model's word because the earlier
searches returned no source records, and a headquarters accepted on weak evidence.
A field already searched for and not found is not asked again. A second unproven
answer does not replace the first, and a search that failed stays owed. Scoring,
qualification and the hand-off checks are the same as for any other company.
`RESEARCH_REFRESH_OUTDATED=false` turns both off and reuses stored research as it is.

**One company, one record.** Inside a discovery batch a second domain, proven
alias or name of a company the batch already holds is left out before research
(`same_company_in_batch`). After research has said who each company is (its
proven aliases and legal name), a second record of one company is dropped before
it is saved or scored, keeping the one already scored under the run, and a record
whose proven alias is a stored company this run excludes is that company
([discovery/identity.py](src/csg/discovery/identity.py)).

The state of a stored company is only what research accepted for its
headquarters (`hq_state`, else the headquarters value), normalized from codes,
names and `City, ST` text ([geo_scope.py](src/csg/geo_scope.py)). **A discovery
region or a city hub is never taken as the headquarters state** (Augusta is in
Georgia and in Maine). The `same_search_unlocated` rule makes no claim about a
company's state; it only avoids showing a region's search a company that exact
search already processed. A run covers the states of its configured region
(`icp.yaml` `geo.search_regions`), or the one state named by an unconfigured
region such as `TX`; overlapping regions are handled by state, not by name.

Left-out companies cost nothing but the search that returned them: they are
not enriched, claimed, scored, or handed to Outreach, and they are counted in
the run result (`excluded_before_discovery`). Existing research, scores,
evidence, contacts and history are never rewritten because a company was seen
again.

**Top-up.** Round 0 is the original pair of grounded-search queries. Later
rounds keep that shape, add one focus line (other cities, each top practice
area, size-band ends) and name the already-researched companies in the prompt,
which only improves yield: every answer is checked in code. The Google Search
grounding request is unchanged. Limits: `RESEARCH_DISCOVERY_MAX_ROUNDS` (8),
`RESEARCH_DISCOVERY_STALL_ROUNDS` (2 rounds in a row with nothing new means
exhausted), `RESEARCH_DISCOVERY_EXCLUDE_PROMPT_MAX` (300 names per prompt).
Each round is checkpointed, so a quota pause resumes without repeating a paid
round. `RESEARCH_DISCOVERY_EXCLUDE_RESEARCHED=false` restores the original
single pass and the settled-only duplicate rule.

A run that saved researched companies and stopped before scoring them (a worker restart, or a command-line run, which has no job) is finished from what it saved:

```
csg resume-run RUN_ID --dry-run   # list the companies the run saved but never scored
csg resume-run RUN_ID             # score them: no search, no repeated research
```

The companies are found from the run's name on each saved company, not from job checkpoints. A company saved by an older version, with no checkpoint, carries no such name and is never guessed to belong to a run. Run counters are read back from what was saved; a figure that cannot be (the "no ATS board found" count for a company scored before detection recorded it) is reported as unavailable, never estimated.

**Result fields:** `discovery_target`, `eligible_found`, `discovery_shortfall`,
`discovery_rounds`, `discovery_stop_reason` (`target_reached`, `exhausted`,
`round_limit`, `provider_error`, `no_results`, `single_pass`),
`discovery_exhausted`, `excluded_before_discovery`, `outside_after_research`,
`unlocated_matches`. The
Dashboard and `csg discover` show found-versus-requested and why it stopped.

**Reading the database.** Every full-table read goes through `db.select_all`,
which pages by key and stops only on an empty page, so it is correct whatever
the project's `db-max-rows` is.

**Deleting a run.** `DELETE /runs/{id}` answers **409** and deletes nothing while the
run has a job that is `pending`, `running` or `quota_blocked` (any one of several jobs
is enough); let it finish or cancel it first. A finished, failed or cancelled run, and
an unknown run id, behave as below. Then `db.plan_run_delete` / `db.delete_run`: a
company is removed only when no other run owns its research.
- Scored by this run only: removed. Also scored by another run: kept with all its
  research.
- Never scored (claimed, then the pipeline failed or was cancelled): removed
  only when this run is shown to have created it: an `enrich:<domain>`
  checkpoint on one of its jobs, a `first_seen` no earlier than its first job, and
  no score, qualification or attempt in any run and no other existing run's job
  that enriched it. Anything unclear is kept. A command-line run has no jobs, so
  its unscored companies are left alone.
- A **suppression-listed company is never removed**, so a do-not-contact listing
  cannot disappear with a run.
- The `research_*` history tables are never touched. Matches never keep a
  company alive. Companies are deleted first and the `runs` row last, so a failed
  delete can simply be retried.
- Once a company row is gone, nothing excludes it: the exclusion index is read
  live from `companies`, so it is eligible again in the next run.

**Database requirement:** migration 005 must be applied (see **Applying schema
migrations** below). Without it, attempting to save a match will fail.

## Deleting a company

The trash icon beside a company's Save icon in the Companies table (`DELETE /companies/{domain}`,
`db.delete_company`) permanently removes that one company, from every run. No migration is needed.

- **Removed:** the company record and, by `ON DELETE CASCADE`, its job postings, discovery sources,
  scores, qualifications and attempts, contacts, saved entry, run matches, research assessments and
  evidence; and the job checkpoints holding its research or saved model replies.
- **Rediscovery:** nothing de-duplicates against the domain afterwards, so a later run can find and
  research it again (spending Gemini and Hunter quota again).
- **Kept:** the append-only `research_*` history (scores are copied into it as they are deleted), a
  run's recorded Top-N `advancement` list, job results and usage telemetry. The owner can erase the
  history with `purge_research_history` in the SQL editor.
- **Outreach too:** before it removes its own record, Research asks the Outreach Agent to forget the company
  (`DELETE /outreach/prospects/{domain}`): the prospect, every campaign item for it and those items'
  drafts, conversation, follow-up ledger and audit events. Campaigns stay (even with no items left) and
  Calendly bookings are only un-linked. The order is Research check, then Outreach, then Research, so a
  failure never leaves an orphan: if Outreach is unreachable nothing is deleted anywhere (502); if a
  campaign item was already sent or answered the call is refused (409) until the request carries
  `confirm_engaged=true` (the Dashboard sends it only after showing that warning); if the last Research step
  fails, the answer says the Outreach records are already gone and the same call can be repeated.
  `GET /companies/{domain}/delete-plan` counts everything on both sides first (reads only) and is what the
  Dashboard's confirmation shows. Without `OUTREACH_API_BASE` (standalone Research) the Outreach step is
  skipped and reported as `not_configured`.
- **Refused (409):** a suppression-listed company (remove it from Settings first), and while a job
  that could use it is unfinished (any running discovery, or a pending, running or quota-blocked job
  of a run that holds the company). A command-line run has no job record and cannot be detected.
- Another stored company that lists the domain as its own alias is reported, not changed; it can still
  cause a later run to treat the domain as that company.

## Applying schema migrations

`CREATE TABLE IF NOT EXISTS` only affects a brand-new Supabase project — it
does not retroactively alter tables that already exist. Schema changes on an
already-provisioned project need `ALTER TABLE` statements, pasted into the
Supabase SQL editor by hand (the `RESEARCH_SUPABASE_SERVICE_KEY` used everywhere else
is a PostgREST REST key, not a Postgres connection string, so nothing here can
run DDL for you).

`schema.sql` now carries its own `ALTER TABLE` block at the bottom, so running
the whole file is safe on both new and existing projects. Numbered migrations
live in [migrations/](migrations/):

- [001_autonomous_discovery.sql](migrations/001_autonomous_discovery.sql) —
  adds `companies.{revenue,funding,description,region}` and
  `job_postings.{delivery_fit,practice_area}`, and converts
  `companies.employee_count` from an integer to a JSONB provenance envelope.
  Without it, researched firmographics are silently discarded on write.
- [002_api_usage.sql](migrations/002_api_usage.sql) — adds the `api_usage`
  table the Settings > Usage & Quota tab reads from. Without it,
  `GET /settings/usage` just returns all-zero data instead of erroring.
- [003_job_discovery_fallback.sql](migrations/003_job_discovery_fallback.sql) —
  adds `companies.{job_discovery_method,job_source,hiring_signal,job_discovery_notes}`
  for the ATS → careers-page → web-search → unknown fallback chain (see
  **Job discovery fallback chain** in [WORKFLOW.md](WORKFLOW.md)).
- [004_qualification_attempts.sql](migrations/004_qualification_attempts.sql) —
  adds the `qualification_attempts` table (see **Running it** above). Needed
  on any existing project to get per-domain qualify failure tracking, the
  Company Detail page's failure state, and the retry-failed banner/route —
  without it those simply have nothing to read and behave as if nothing has
  ever failed.
- [005_company_dedup.sql](migrations/005_company_dedup.sql) — adds the
  `run_company_matches` table and a `NOT VALID` CHECK constraint on
  `companies.domain` to ensure new writes use the canonical bare-host form
  (no scheme/www/port/path, lowercase — see [src/csg/dedupe.py](src/csg/dedupe.py)).
  This migration is required for global company de-duplication across runs
  to work — without it, matching existing companies and saving the match
  records will fail. See **Global company de-duplication** below.
- [011_gemini_adaptive_queue.sql](migrations/011_gemini_adaptive_queue.sql) —
  adds shared Gemini admission state and durable quota-blocked job deadlines.
  Apply this migration before deploying the adaptive queue code.

Earlier migrations, kept in `scratchpad/` as a record:
- [migration_add_fk_cascades.sql](scratchpad/migration_add_fk_cascades.sql) —
  `ON DELETE CASCADE` on every table that references `companies.domain`, so
  deleting a company also deletes its postings/scores/qualifications/saved
  entry/contacts/suppression row in one step.
- [migration_add_run_label.sql](scratchpad/migration_add_run_label.sql) —
  adds the `runs.label` column used for naming a research run (see above).

If you add a column or constraint to `schema.sql` going forward, write the
matching `ALTER TABLE` migration alongside it and note here once it's been
run against the live project.

## Database usage

Supabase's Free Plan is limited by bytes answered and by requests, so repeated reads name their columns and ask once:

- The run list reads the few values that decide "stalled" (`db.stalled_by_run`), not the saved research behind them. Resume uses the same rule through `db.stalled_companies`.
- The worker finds pending, lapsed and unblocked jobs with one query and slows down when idle (`RESEARCH_WORKER_IDLE_POLL_SECONDS`). Claiming, leases and heartbeats do not depend on it.
- A progress socket checks a job's status and update time, and reads the row only when they moved. It repeats an unchanged snapshot every 15 seconds so the browser knows it is alive.
- `GET /db-usage` and the Usage page show requests and bytes per table since the server started.

`tests/test_supabase_usage.py` holds the budgets. Settings and monitoring: [DEPLOYMENT.md](../DEPLOYMENT.md#supabase-usage).

## Known limitations

- **Gemini quota and queue** — Discovery, enrichment, and qualification use
  Gemini 3.8 Flash through the shared adaptive queue. The controller starts
  at `GEMINI_QUEUE_START_RPM` (default `0.5`), learns from successful calls,
  and backs off on RPM/TPM/capacity errors. Daily/monthly quota exhaustion
  preserves the durable job as `quota_blocked`; inspect `GET /gemini-queue`
  and resume via `POST /gemini-queue/resume` or `POST /jobs/{job_id}/resume`.
  Tavily, Groq, and Anthropic are not automatic AI fallbacks.
- **ATS detection has real, structural coverage gaps**, not just missed
  edge cases: iCIMS, Taleo, and Jobvite have no reader (no reliable public,
  unauthenticated API was found), and Phenom renders career sites entirely in
  client-side JS. Nineteen providers *are* covered — Greenhouse, Lever, Ashby,
  Workday, SmartRecruiters, Workable, BambooHR, Rippling, Oracle Recruiting,
  UKG Pro Recruiting, Recruitee, Breezy, ADP Workforce Now, Gem, JazzHR,
  TriNet Hire, Pinpoint, ApplicantPro and Paylocity. See
  [src/csg/ats/\_\_init\_\_.py](src/csg/ats/__init__.py)'s module docstring
  for which are read only from a link and which may be token-probed.
- **Careers sites that refuse automated reads (403) stay unread.** Nothing
  tries to get past a refusal, and for the blocked companies studied no other
  public source was found
  ([report](docs/research_quality/alt_sources_and_discovery_2026-12-24.md)).
  The grounded-search job lookup is off unless `RESEARCH_JOB_SEARCH=true`; in a
  20-company trial it verified no openings
  ([results](docs/research_quality/phaseF_trial_results_2026-12-24.md)).
  A company that falls into one of these gaps (or has a fully JS-rendered
  site with no static signal at all) is never scored, exported, qualified,
  or displayed as "confirmed zero openings" — every layer (scoring,
  CSV/JSONL export, `csg qualify`'s LLM context, the CLI, the Dashboard, and
  the Outreach hand-off) carries `hiring_signal` (`"confirmed"` |
  `"unknown"`) end-to-end specifically so this distinction survives instead
  of collapsing into an ambiguous zero. See
  [src/csg/jobs_discovery.py](src/csg/jobs_discovery.py)'s module docstring
  for the ATS → careers-page → UNKNOWN chain.
- **No automated end-to-end test.** A full run makes real HTTP calls to live
  career-site ATS boards and, for `qualify`/discovery/enrichment, real LLM
  API calls — see [WORKFLOW.md](WORKFLOW.md) before wiring one up. Playwright
  (browser automation) could not be installed in this environment (its
  browser binary download was blocked by the network); e2e verification so
  far has been done by driving the FastAPI backend directly and inspecting
  Supabase and the running frontend by hand, plus mocked integration tests
  (`httpx.MockTransport`, fake fetchers) for every provider- and
  service-boundary interaction — see **Tests** above.
- Every Supabase read is a real network round trip (roughly ~0.4s each,
  hosted PostgREST) — unavoidable without adding caching or a pooled
  connection, neither of which is in place. Endpoints that used to issue one
  such call *per row* (Companies' state/keyword filters, the Saved list) have
  been fixed to batch instead, but a page load is still at least a couple of
  sequential round trips.

## Continuing a run (Top N 0, or an unfinished one)

A run keeps the tiers it was started with (A, A + B, or A + B + C). To stop after scoring and decide later, tick
"Stop after scoring" on the run form (or send `auto_qualify_top: 0` with `auto_qualify_tiers`).

**Dashboard:** Research, Companies, choose the run, "Continue run". Pick the tiers (the run's own are pre-selected;
a run that recorded none asks you to choose) and an optional Top N limit, check the list and the Hunter figure, and
confirm. Qualification, contact discovery, Outreach import and campaign drafting run as one job.

**Command line** (same steps; a dry run unless `--apply`):

```bash
csg advance RUN_ID                          # show the plan
csg advance RUN_ID --tiers ABC --limit 10   # show a different choice
csg advance RUN_ID --tiers ABC --limit 10 --apply
```

- Nothing is discovered, researched or scored again.
- A run records its selection **once**. Continuing it later works on exactly those companies and only does what is
  missing: nothing is qualified or searched twice, and no company gets a second card. To add Tier C afterwards use
  `csg extend-tier-c`.
- Without a limit every company of the chosen tiers is selected. Tier D never is.
- Nothing is approved or sent.
- Job openings count for 14 days after their source was read, so continue within that time.

API: `GET /runs/{id}/advance?tiers=&limit=` (plan), `GET ...?summary=true`, `POST /runs/{id}/advance`.
