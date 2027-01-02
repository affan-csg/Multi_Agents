# CSG Outreach Agent

Personalizes and sends outreach to prospects qualified by the Research Agent,
and — via the **Conversation Agent** bundled in this project — handles what
happens after the send. Also includes two independent, fully additive
sibling layers that observe outcomes and feed guidance back into future
drafts: the **Feedback Learning Agent** (learns from individual draft edits)
and **Campaign-Level Optimization** (compares whole campaigns and strategies
against each other). Neither modifies or routes through the other, and
either can be removed without affecting anything else in this agent. A third
sibling, the **[Calendly Integration](#calendly-integration)**, layers a real
Calendly API sync + webhook receiver onto the Dashboard's Calendly page
(Bookings tab) — optional, and the page behaves exactly as before without it
configured.

**It never touches the Research Agent's database.** It pulls qualified
companies over HTTP from Research's own API, caches them locally, selects the
top-N into a campaign, drafts a personalized email per prospect (LLM, using
Research's own `pain_summary`/`recommended_angle`), and sends it.

Everything after Sent — Waiting, Replied, Booked — belongs to the
[Conversation Agent](#conversation-agent-agent-3), which is **off by default
per campaign**. Until you switch it on, those stages are moved by a person
exactly as they always were.

**Import + campaign creation can happen two ways**: by hand (CLI or the
Dashboard's Prospects/Campaigns pages), or **automatically**, triggered by
the Research Agent right after it qualifies + finds contacts for a run's
Tier A/B companies — see [Research_Agent/README.md's "Outreach
hand-off"](../Research_Agent/README.md#outreach-hand-off). Either way, the
exact same `import_prospects()`/`create_campaign_from_prospects()` code runs
— this agent has no separate "automatic" code path, only a caller that hits
the same `POST /import` / `POST /campaigns` routes its own frontend uses.
Sending is never automatic either way — a campaign always stops at a
drafted, reviewable state.

```
Research Agent's API ─► Import ─► Campaign (top-N) ─► Personalize ─► Send
     (by hand, or automatically                                        │
      after Research qualifies a run)                                  │
                                    Needs Review ─► Pending ─► Sent ─► Waiting ─► Replied ─► Booked
                                   └────── Outreach Agent ──────┘ └─ Conversation Agent ─┘
                                                                    (when switched on; a
                                                                     person otherwise)
```

A research run is *meant* to back at most one real campaign — creating a
second against the same run is blocked in the Dashboard's campaign-creation
form (client-side UX rule in
`Dashboard/src/pages/outreach/Campaigns.tsx`). Additionally, `POST /campaigns`
now enforces a server-side guard: any prospect domain that already has an
active `outreach_items` row (stage is not `failed`) in another campaign is
skipped from this campaign, preventing re-queuing of companies already in
flight. The synthetic Test Campaign is exempt since its `research_run_id` is
always `null`.

This server-side guard protects genuinely qualified/active prospects even if
the Research deduplication check ever misses — a safety net against the edge
case of clicking "Create Campaign" twice for the same run. If every prospect
is already queued elsewhere, the existing "no eligible cached prospects" error fires.
(Failed items do not block — a company that said no can be re-queued if
a later research run qualifies it anew.)

## Who can be emailed

`outreach/recipients.py` is the one rule, used by import, campaign creation, approval and redrafting.

| Hunter status of the address | Effect |
|---|---|
| `valid` | nothing holds the item for its address; it still starts in `needs_review` and a person approves it |
| `accept_all`, `unknown`, `webmail`, none | `needs_review` until a person approves it |
| `invalid`, `disposable`, or no address | never chosen, and never sendable; the company is still imported and gets its item, in `needs_review` as **Contact needed** until a contact is found or typed in |

The one recipient per company is a senior decision-maker if any has a usable address, else anyone who
does; within each, HR/recruiting first, then engineering, then leadership or procurement. On
re-import, an unsent item keeps its recipient while that address is still usable. If it disappeared,
changed or stopped being `valid`, a `pending` item returns to `needs_review`. Sent items are not
touched. To pick up a contact found later: run **Find contacts** in Research and import the run again; the
existing item takes the new address (still `needs_review`).

**Adding a contact by hand (`outreach/manual_contact.py`).** A Manual Review card with nobody to write to offers
**Add Contact & Write Email** (`POST /items/{id}/contact`): full name, job title, work email, optional LinkedIn
profile, where it came from and notes, and the subject and body written exactly as typed (either may be
half-written; it is saved and reopened as typed, never replaced by a generated draft). The contact is
**unverified** (only Hunter can make an address `valid`), is kept on the existing prospect so every re-import keeps
it, and becomes the recipient when the item has none. It updates the same item in place, so there is never a
duplicate item, and the same address is never held twice.

**The company's contact manager.** The Prospects page's contacts button and the campaign drawer's **Manage
contacts** open every contact the company holds, found by Research or typed in, with its verification, source and
notes, who the **company default** is (what the Prospects page shows) and the history of who was chosen when
(`GET /prospects/{domain}/contacts[?item_id=]`, `POST /prospects/{domain}/contacts`,
`POST /prospects/{domain}/default-contact`). From a campaign email a person can use any contact for that email, add a
new one, or make anyone the company default. **Each campaign keeps its own recipient**: choosing someone for one
campaign makes them the company default too, but never changes who another campaign writes to (`recipients.for_item`),
a re-import keeps each campaign's person while they are still a usable contact, and nothing is ever deleted from the
history (`tests/test_manual_contact.py`). Adding a contact or saving the draft never approves or sends: the item stays in Manual Review
until a person approves it (`POST /items/{id}/approve` records which unconfirmed address they agreed to, and Send
checks it again before every email). Companies Research already holds that earlier versions left out for want of an
address are recovered the same way as any later contact: import the run again (Research is only read, nothing is
researched again) and use **Add prospects** on the campaign (`tests/test_manual_contact.py`).

**Importing prospects into a campaign.** An import (`POST /import`, Prospects page) only fills the local prospect
cache: a campaign card exists only because something created an `outreach_items` row. To put cached companies into a
campaign you name, use any of: the Prospects page's **Add to campaign** choice (an import started with `campaign_id`
adds each eligible imported company in the same job; the page never picks a campaign for you and an import waits until
you choose a campaign or "Import only"), the campaign's **Add prospects** button (`GET /campaigns/{id}/addable-prospects`
lists every cached company with what adding it would do; `POST /campaigns/{id}/prospects` with `domains` or `run_id`
adds them), or `outreach campaign add-prospects CAMPAIGN_ID --domain x.com [--dry-run]`. Eligibility is the one rule of
campaign creation (Research's recorded Top-N selection, `p.advanced`, and a qualified tier). Every added company is a
Manual Review card; nothing is approved, moved to Pending or sent. A company that already has a card in that campaign
(any stage) is left exactly as it is. Uniqueness is per campaign (`UNIQUE (campaign_id, research_domain)`), so a company
may be in several campaigns, each card with its own recipient and draft: a card elsewhere is listed on the added row
(`other_campaigns`) and changes nothing, except that a company another campaign has already contacted (sent, waiting,
replied, booked, declined) is held back (`engaged_elsewhere`) unless confirmed (`confirm_engaged`; the Dashboard sends it
only for companies a person ticked, and never pre-ticks them). The answer lists `added`, `already_in_campaign`,
`engaged_elsewhere`, `not_eligible` (with the reason) and `not_imported`, so repeating the call adds nothing
(`tests/test_add_prospects_to_campaign.py`). Note that campaign creation from a run (`create_campaign_from_prospects`)
still skips any company that has a live card in any campaign; only the explicit add-prospects step crosses campaigns. The campaign's own `research_run_id` is not changed or
required to match.

**Reconciliation (an import with a `campaign_id`).** When an import is run with a `campaign_id`, the job reports a
`reconciliation` block computed from the database after it has imported and carded: `selected` (the requested
`domains`), `carded` (every selected company that now has a card in that campaign), `missing` (selected companies
with no card and no fetch failure), `fetch_failed` (companies whose Research detail could not be read this pass, with
`retryable`), and `complete` (true only when nothing is missing and nothing failed). This is how the Research hand-off
knows whether every selected company really reached the campaign instead of trusting an import that reported `done`
after silently skipping some (`api._reconcile_campaign`, `tests/test_handoff_reconciliation.py`). A cache-only import
(no `campaign_id`) reports no `reconciliation` block. The import still never aborts the batch for one company and
still surfaces `fetch_failed` for a safe, idempotent retry.

**Which campaign a run is already using (`GET /runs/{run_id}/campaign`).** A run may have more than one campaign
tagged with its `research_run_id`: the automatic hand-off's deterministic campaign, a manual "New campaign" made for
the run (a different, name-based id), or both. This read-only route tells Research which one the run is actually using
— the campaign that already holds the most of the run's cards, oldest first on a tie (a deterministic, idempotent
answer); `campaign_id` is `null` when the run has no campaign yet. The Research hand-off and `csg complete-handoff`
use it so recovery reconciles **that** campaign instead of minting a second one under the deterministic id and
splitting the run's cards across two (`db.campaigns_for_run`, `api.run_campaign`, `tests/test_run_campaign_lookup.py`).
A run with no campaign falls back to the deterministic id; an older Research that never calls this route is unaffected.

**Exporting a campaign to Excel.** On the Dashboard's Campaigns page the kebab menu of each campaign has **Export to
Excel** (`GET /campaigns/{id}/export/excel`, `outreach/export_excel.py`). One row per company and contact of that
campaign, built when the option is chosen and never stored: company, domain, contact name, email and job title,
email subject and body, campaign stage, why a held item is held, email verification (Verified / Accept-all /
Unverified / Invalid / No email), and the dates created, last updated and sent. Items in every stage are included,
held ones first. No internal id, key, message id or sending mailbox is exported, every cell is text (a subject that
begins with `=` cannot run as a formula), and an empty campaign gives a workbook with the headings only. It reads the
campaign and changes nothing (`tests/test_campaign_export.py`). `openpyxl` is now an Outreach dependency.

**Exporting every campaign at once.** The Campaigns page header also has **Export all campaigns**
(`GET /campaigns/export/excel`, `export_excel.all_campaigns_to_bytes`): one Excel workbook with a **worksheet per
campaign**, each sheet built by the same code as the single-campaign export, so a sheet is identical to that
campaign's own download (same columns, formatting, order and data). Sheets follow the campaigns' created order; each
is titled from its campaign's name, made legal for Excel (<=31 chars, none of `:\/?*[]`) and unique (a shared name or
one truncated to the same title gets a ` (2)` suffix). It is dynamic -- a sheet for whatever `list_campaigns` returns
now, so added or removed campaigns are reflected without any change -- read-only, and with no campaigns gives a valid
workbook with a single headings-only sheet (`tests/test_all_campaigns_export.py`). The per-campaign export is
unchanged.

**Fixing a held draft by hand never approves it (`outreach/draft_review.py`).** An item sits in `needs_review` for
independent reasons: the recipient, research Research does not stand behind, or because personalization failed
(the generic fallback template). After any edit of the draft -- an instruction sent to `/items/{id}/revise`, text
saved by hand with `POST /items/{id}/draft`, or `POST /items/{id}/recheck` for a card fixed before this existed --
one rule decides whether the message is personalized now and says what else still holds the item. **The item
never moves: only a person's approval (`POST /items/{id}/approve`) puts an item in `pending`.**

- the message must be real (a subject of at least two words with no line break, a body of at least 30 words
  without the signature), have no unresolved placeholder (`{{name}}`, `[Company]`, `<first name>`,
  `BODY_UNAVAILABLE`, ...), not be the generic template with names filled in (word-level similarity to the
  fallback template for that company, 0.8 or more), and state at least two things Research knows about the
  company that the template and the company's own name do not carry (its description, qualification angle, score
  reasons, region, industry and open roles are compared; nothing is asked of a model);
- whatever the check finds, the item stays in `needs_review` (an item already `pending` stays as it is): the
  response and the card say whether personalization is resolved and which other holds remain (a missing,
  invalid, accept-all, unknown or changed recipient, weak research), so a person can decide; `promoted` in the
  response is always `false`;
- every edit is recorded in the item's history (`draft_edited`: source, whether personalization is resolved, the
  problems, what else still holds it); there is no stage change, no recipient is written and nothing is approved;
- redrafting (`/items/{id}/redraft`, `/campaigns/{id}/redraft-generic`) follows the same rule: a better draft
  never moves an item to `pending` either. Only an item that is already `pending` can change, and only
  backwards, to `needs_review`, when its recipient disappeared or changed;
- **every new item starts in `needs_review`** (campaign creation, an import, "Add prospects"), even with a `valid`
  address, strong research and a personalized draft: the card then reads "Awaiting approval". The only way to
  `pending` is a person's `approve`. A hand-typed contact is never `valid`; it is approved the same way;
- **an approved email that is edited goes back.** A `pending` item whose subject or body is changed by `/revise`,
  `/draft`, `/contact` with a draft, `/redraft` or `/redraft-generic` returns to `needs_review` (a `stage_change`
  by `system` with `edited_after_approval: true`) and must be approved again; saving identical text changes
  nothing. The new approval records the recipient and its verification again;
- being in `pending` sends nothing. A person still starts every send, and the last check below still runs for
  each item.

A card whose message was fixed by an earlier version can be checked again with `POST /items/{id}/recheck`; that
only reports, it never moves it. If Research knows nothing about the company the message can be compared with,
the check cannot say it is specific. Either way a person approves the item.

**The last check is at Send.** Whatever put an item in `pending` (an approval, a redraft, an import, a row
from before these rules), `pipeline.send_campaign` checks each item again right before its email. It is
**not** sent, and goes back to `needs_review` with the reason in its audit trail, when

- the address cannot be used (missing, `invalid`, `disposable`, malformed);
- it is not the address the draft was prepared for (`to_email`): a different person is a different email;
- Hunter has not confirmed it (`accept_all`, unknown, webmail, none) and no person approved **that exact
  address**. The approval is the `stage_change` into `pending` made by a person; it records the address
  and Hunter's status (`detail.recipient`, `detail.verification`). An approval made before the address was
  recorded, or a move into `pending` by the system, does not count.

A `valid` address needs no approval. Nothing is marked failed and no draft, event or recipient record is
deleted; the job result lists what was held (`held`). On the board a `pending` card Send would hold shows
why ("Accept-all email", "Unverified email", "Invalid email", "Recipient changed"), and a person can
approve the address in place (`POST /items/{id}/approve` also accepts such a `pending` item) instead of
waiting for Send to return it. The synthetic Test Campaign (`*.csg-internal.invalid`, sent to your own
mailboxes) is exempt. The rate limit, the draft that is sent and auto-send are unchanged.

## Stack

- **Backend**: Python (FastAPI + Typer CLI), talking to its own Supabase
  project (Postgres) over PostgREST via `httpx` — see
  [src/outreach/db.py](src/outreach/db.py). This is a **separate** Supabase
  project from the Research Agent's; the two never share a database.
- **Frontend**: none of its own by design. Its pages
  (Prospects/Campaigns/Campaign Detail) live in the
  [Dashboard](../Dashboard)'s `src/pages/outreach/`, the same way every other
  agent's UI is reached — see Dashboard's README.
- **Email**: provider-agnostic SMTP (`src/outreach/channels/email.py`) —
  works with Gmail SMTP relay, SendGrid, Postmark, SES, etc., whichever
  `SMTP_HOST` points at.

## Setup

1. **Python deps** (requires Python ≥3.11):
   ```
   pip install -e .
   ```
2. **Environment**: copy `.env.example` to `.env` and fill in:
  - `OUTREACH_SUPABASE_URL` / `OUTREACH_SUPABASE_SERVICE_KEY` — required for everything. Get
     these from **this** Outreach project's Supabase Settings → API page —
     not the Research Agent's project.
   - `RESEARCH_API_BASE` — where the Research Agent's backend is running
     (defaults to `http://127.0.0.1:8000/research`, i.e. `config/outreach.yaml`'s
     `research.api_base` unless overridden here — that default matches the
     [single-port server](../Server); running Research standalone instead
     means `http://127.0.0.1:8000` with no `/research` suffix). Outreach
     pulls prospects from `GET /runs/{run_id}/companies` and
     `/companies/{domain}` — the Research Agent's backend must be running
     for imports to work.
   - `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` — required
     to actually send email. For Gmail: use an **App Password**
     (myaccount.google.com/apppasswords, needs 2FA enabled), not your normal
     Gmail password. Leave these blank and set `sending.dry_run: true` in
     `config/outreach.yaml` to exercise the pipeline without sending real
     email.
   - `OUTREACH_FROM_EMAIL` / `OUTREACH_FROM_NAME` — the From header on sent
     mail.
   - `GEMINI_API_KEY` — optional, the **only** language-model key the
     Outreach Agent reads. It personalizes the drafted email from a prospect's
     `pain_summary`/`recommended_angle`, or (if that's not available yet)
     from other cached research fields directly, and also serves revisions,
     redrafts and the whole Conversation Agent (reply classification, replies,
     follow-ups). Every call goes through
     [src/outreach/llm.py](src/outreach/llm.py): one provider (Gemini), one
     key, no key rotation (`GEMINI_API_KEY_2`, `_3` ... are not read), no
     Anthropic/Groq/Tavily fallback and no web-search drafting. A transient
     rate limit or outage is retried once (pause capped at 10 s); a missing
     or rejected key and an exhausted daily quota are not. Each request has a
     45 s timeout. Without a working key a plain templated email is drafted
     instead (see [src/outreach/personalize.py](src/outreach/personalize.py))
     and the reason is shown: `draft_failure` on the board item (a
     `draft_failed` event), `draft_failure` in the redraft response, and a
     named reason in the 502 text of revise/reply calls and in the
     Conversation Agent's tick errors. Failure codes: `no_key`, `auth`,
     `quota_daily`, `rate_limited`, `unavailable`, `empty_response`,
     `bad_request`, `error`, plus `unparseable` and `no_research_data`.
     In the combined Server the process shares one `GEMINI_API_KEY` (and one
     Gemini quota) with the Research Agent.
     **A failed redraft or revision never replaces your text.** If the model
     cannot answer when an item that already has a subject and body is
     re-drafted (single or bulk), that subject and body are kept exactly as
     they were, the reason is recorded (`draft_failed` event with
     `kept_existing_draft`) and returned (`draft_failure`, `kept_existing_draft`),
     and nothing is approved, promoted or sent; a failed revision answers 502
     and changes nothing. Only a first draft with nothing to keep (or a company
     with no research at all) falls back to the template.
     **Known risk (unchanged behaviour, now visible):** if the model fails
     while classifying a reply, the reply is treated as `unclear` exactly as
     before — the card still moves to Replied and `unclear` is a replyable
     intent, so with a campaign's Auto Reply ON an `unclear` reply can still
     be answered automatically if the draft call then succeeds. The tick
     error and a `classification_failed` event on the item now say it was
     a model failure, not a genuinely unclear reply. Auto Reply is off by
     default; leave it off while Gemini is failing.
3. **Database**: paste [schema.sql](schema.sql) into **this** Outreach
   Supabase project's SQL editor (a fresh project, separate from Research's).
   On an existing project, re-running the whole file is safe
   (`CREATE TABLE IF NOT EXISTS`/`ADD COLUMN IF NOT EXISTS`), or apply just the
   individual migration files in `migrations/` (e.g.
   [005_learning_agent.sql](migrations/005_learning_agent.sql) for the new
   Learning Agent tables).

## Verified facts only

Every draft, revision, quality check, reply and follow-up reads the company through `outreach/verified.py`.

- A company claim (description, industry, business category, headquarters, headcount, region) is used only
  when Research marked its field supported (`field_support` in the company record). No flag means not used.
- `pain_summary`, `recommended_angle` and score explanations are never put in a prompt. Open roles are.
- A company imported before Research sent the flag has no usable claims until it is **imported again**.
- A stored model-written email from before this rule returns to review once, at send time, when its company
  holds an unverified claim. A later approval stands.
- An automatic reply or follow-up that states an unverified value word for word is kept as a draft.
  A paraphrase is not detected.

## Draft quality, research context and CSG positioning

Drafting runs through **pipeline v2** (`personalization.pipeline: v2`, the default; `v1` restores the earlier prompts
unchanged and needs no other change). Everything below is deterministic code around the one model call
([llm.py](src/outreach/llm.py)); none of it calls Gemini by itself, and **none of it approves, promotes, holds, blocks or
sends an email** -- a person's approval (`POST /items/{id}/approve`) is still the only way to `pending`.

- **Research context** ([context.py](src/outreach/context.py)). A numbered *fact sheet* is built only from what Outreach already
  holds for the company (no Research call, no Research change): company facts `F1..Fn` (the stored description, industry,
  region and, only when Research recorded them with a source link and not as an estimate, business category, headquarters
  and headcount band; funding and revenue are never offered), and up to three current roles `R1..R3` -- ranked by an
  own-page link, a practice area and a job description, near-duplicate titles merged, searched-for leads no employer page
  confirmed left out -- each with location, employment type, how long it has been open and a short excerpt of its job
  description with equal-opportunity text, benefits and pay removed. Research's score explanation is not sent to the model;
  `pain_summary`/`recommended_angle` go in as "analyst notes -- do not quote". A company whose research Research does not
  stand behind (`needs_evidence_review`) contributes no profile facts. Unknown hiring data reads "does NOT mean they are
  not hiring".
- **CSG positioning** ([config/csg_positioning.yaml](config/csg_positioning.yaml), [positioning.py](src/outreach/positioning.py)).
  A claim has a `status`; only `confirmed` claims are ever shown to the model, offered by `select_angle` (a deterministic match
  of the roles' practice area, title keywords and delivery fit) or counted as support by the quality check. **Today six claims
  are confirmed:** the one-line description production emails already used, and five capabilities the business owner confirmed
  on 2026-12-18 -- direct hire, contract staffing, contract-to-hire, US onshore talent sourcing and LATAM nearshore talent
  sourcing. The practice areas, the Pakistan offshore pool and the three older outreach-prompt models (embedded teams,
  recruiting-as-a-service, executive search; no source) all stay `needs_confirmation` until a person confirms them, and
  there is no proof point (client, result, number). A confirmed claim must name a `source`; a malformed file confirms nothing.
  A `never_claim` list bans guarantees, past results, placement counts, client names, years in business, speed, vetting and
  savings claims outright. To switch a claim on, edit its `status` -- no code change.
- **Drafting** ([drafting.py](src/outreach/drafting.py), [prompts/outreach_email_v2.md](prompts/outreach_email_v2.md)). The
  model gets the fact sheet, the confirmed claims, an opening style and a closing-ask style chosen **by code** from closed
  lists (constrained by the facts that exist, rotated by position in the campaign, and away from the previous draft on a
  redraft), the campaign's earlier openings and asks to avoid, the learning/optimization guidance before the output rules, and
  a JSON output contract (`subject`, `body`, `facts_used`, `csg_claims`). The SDK's response-schema option is **not** used (it is
  unverified on the Express Mode client without a live call): JSON is requested in the prompt and parsed leniently, and the
  older `SUBJECT:`/`BODY:` answer is still accepted. The greeting (the contact's first name, computed in code) and the exact
  signature are added by code, so a duplicated or missing signature cannot happen.
- **Quality check** ([draft_quality.py](src/outreach/draft_quality.py)). `evaluate()` returns coded issues, each an `error` or a
  `warning`: *format* (subject, markdown, leftover `SUBJECT:`/`BODY:`, placeholders, length, signature once and last, greeting),
  *personalization* (the generic template, weak or missing company context -- reusing `draft_review.check`), *unsupported claims*
  (any number, amount, percentage or year not in the fact sheet or confirmed claims, technologies and job titles the research does
  not mention, "not hiring" wording, banned claims, an unconfirmed CSG service, fact or claim ids the sheet does not hold),
  *language* (internal jargon such as Tier A or ICP, stock phrases, a repeated sentence, more than one ask). At creation, an
  error, a repeated draft or weak/generic writing triggers up to `quality.repair_attempts` (default 2) repair calls, each listing exactly those problems (at most three model calls per draft;
  the better text is kept; a failed repair keeps the first draft). A draft that still has problems is kept **with them attached**.
  The result is stored as a `draft_checked` event (no migration) and shown on the board (`draft_quality`), in the drawer's
  "Draft check" panel and as a card chip; it is refreshed after every redraft, revision, manual save and re-check.
  The Dashboard shows it only while a card is in Needs Review: once approved (Pending), the card, its drawer and the banners show no check, hold or recipient warning at all. An address Send would still refuse is not announced either: Send returns that card to Needs Review with the reason.
  Thresholds are in `personalization.quality` in `config/outreach.yaml`.
  Stock phrases are matched on normalised text (typographic apostrophes, dashes and spacing cannot hide one) and include the
  stock cold-email opener in any person or tense ("I'm / we are reaching out", "wanted to reach out", "writing to introduce");
  a plain closing such as "feel free to reach out" is not one. The fact sheet picks its three roles from **all** of Research's
  postings (`raw_prospect["postings"]`), not only the ten cached in `open_reqs`, when that list provably extends the cached one
  (`context.posting_pool`); drafting, revising and every check share one sheet (`context.sheet_for`).
  **Which rules made a result.** Every recorded check carries `rules` (a fingerprint of the checker version and the positioning
  guide: claim statuses, wording, banned patterns, style) and the board's `draft_quality` says `rules_current` (`true`, `false`,
  or `null` for a result recorded before fingerprints existed). A result made under older rules is therefore recognisable.
  `draft_quality.refresh_stale(conn, cfg, campaign_id, apply=False)` re-checks such drafts: a dry run by default, and when
  applied it only appends one more `draft_checked` event (`source: "refresh"`) per draft -- no stage, approval, recipient,
  subject or body is touched and no model is called. Checks are made by whichever process serves the request, with the guide
  that process has loaded: after editing `config/csg_positioning.yaml` the running service must be redeployed or restarted
  before its checks use the new guide.
- **The campaign quality gate** (`quality_gate.py`; orchestration only, the rules stay in `draft_quality`/`positioning`).
  After the drafts of a campaign creation, "add prospects" or an import into a campaign, each NEW draft is judged against every
  other draft of the campaign (a copy is flagged on both sides), one that the campaign made unresolved gets one redraft
  (model-written and never edited by a person; kept only if the same checker scores it strictly better), results recorded under
  older rules are refreshed, and what is still unresolved after the retries (any error, repeated wording, `weak_personalization`,
  `generic_language`, `missing_context`) shows on the card as the hold reason `draft_quality` ("Draft needs fixes") with the
  check's own reasons, in place of "Awaiting approval". It never approves, moves or sends anything; a person can still approve it,
  and a `pending` card is not held for it. Entry paths that run through it: campaign creation, add-prospects/import-into-campaign
  (`ingest._create_items`: every draft is checked, including the generic template and the v1 pipeline), a person's redraft,
  bulk re-draft, revise, a typed save, a recipient change and a re-check (`api._record_quality` / `check_and_record`).
  Three paths used to bypass it and now go through it:
  **Send time** (`pipeline.send_campaign`): a card with no stored email is drafted, checked and kept, then returned to Manual
  Review and NOT sent (the person approved a card, not an email they had read); a card with text but no current check is
  checked first, and if the check cannot run it goes back to review. **Re-import** (`ingest._revalidate_draft`): when the
  company's facts (the fact sheet) or the recipient change, the stored text is re-checked against the new research (no model,
  text never rewritten); an approved card that now has a NEW unresolved problem, or whose re-check could not run, returns to
  review. **Automation loop** (`automation.runner._refresh_quality`): every cycle checks unsent emails that have no result and
  refreshes results made under older rules, for the most recent 50 campaigns, deterministic and append-only; trouble is
  reported under `quality` in the cycle result and never fails the cycle. `GET /items/{id}/preview` only reads: it no longer
  drafts a missing email. Still outside this system: replies and follow-ups the Conversation Agent writes (its own gate,
  `conversation/responder.py`), and a person-typed email, which is checked but never rewritten.
- **Repetition across a campaign.** Each new draft is compared with the campaign's other drafts after names, greeting,
  signature and the approved CSG description are masked out: shared 5-word runs, the opening sentence, the subject (reported only
  once two other drafts share it) and the closing ask (once three do). Ordinary similarities -- the same signature, the confirmed
  CSG sentence, a short common ask, two companies hiring the same role -- are not flagged. Cross-campaign comparison is not done.
- **Revision and redraft.** `revise_message` uses the same fact sheet, the confirmed claims and the existing draft's known issues,
  may add only supported statements, and returns a `note` explaining anything it could not do. A revision that would *add* an
  unsupported claim (after one repair attempt) is **not applied**: the email stays exactly as it was and the response says
  `applied: false` with the reason. A redraft shows the model the text it replaces and avoids its styles. A failed redraft or
  revision still keeps the existing draft (Phase 0), and editing an approved email still sends it back for approval.

## Qualification status — reflecting Research's qualify outcome

A cached prospect's `qualification_failed` flag (`models.ImportedProspect`)
mirrors Research's own `qualification_attempt` for that domain/run:
`true` only when the *latest* qualify attempt over there failed and nothing
has succeeded since (`ingest._to_imported_prospect`). It's refreshed on
every re-import — there is no live join back to Research, so if a company
was retried and fixed on the Research side, re-importing (the Prospects
page's "Import qualified prospects" button) is what picks that up here.

The Prospects page shows this as a distinct "failed" badge (with the
failure reason in a tooltip) in the Qualified column, separate from both
"yes" (has a `pain_summary`) and "—" (never attempted) — see
[Dashboard/src/pages/outreach/Prospects.tsx](../Dashboard/src/pages/outreach/Prospects.tsx).

## Running it

**CLI:**
```
outreach import-prospects --run <run_id>   # pull qualified prospects from Research
outreach campaign create --limit 25        # select top-N cached prospects into a campaign
outreach campaign send <campaign_id>       # draft + send email for pending items
outreach campaign pipeline <campaign_id>   # the 7-stage pipeline board, as a table
outreach item set-stage <item_id> <stage>  # manually advance past 'sent'
```

### Test Campaign — QA fixture, no CLI equivalent

`POST /campaigns/test` (Dashboard: Campaigns → New campaign → "Test Campaign")
creates a fixed, repeatable campaign with two synthetic prospects so the full
pipeline UI (creation, sending, stage changes, kanban drag-and-drop) can be
exercised without touching real prospects or a Research run:

- `affanjan007@gmail.com` → lands directly in `pending` (the synthetic fixture is the one exception to "new items start in review"; it can only email its own test address).
- `affanjan008@gmail.com` → lands directly in `needs_review` (Manual Review).

Both bodies are built from the *same* `personalize._sender_signature()` /
`draft_message()` machinery real campaigns use — never hand-duplicated
content — so a test send looks and links exactly like a real one (signature
block, website link included). See
[`create_test_campaign()`](src/outreach/ingest.py) and `_TEST_PROSPECTS`.

Nothing is ever sent automatically; a person still has to click Send. The
campaign's `research_run_id` is always `null` and `selection` is tagged
`{"test": true}`, which is what exempts it from the "one campaign per
research run" guard below and keeps it from ever being mistaken for a real
campaign in the Campaigns list or Analytics scope selector.

### Running both backends (required for the web app)

Outreach imports prospects from the Research Agent over HTTP, so **both
backends need to be running at the same time**. Normally that means both
through the [single-port server](../Server) (`http://127.0.0.1:8000/outreach`
and `/research`, one process) — see [Server/README.md](../Server/README.md)
for setup and the run command. This section covers running this backend
**standalone** instead, on its own port, e.g. for isolated debugging:

```
# Terminal 1 -- Research Agent's backend, :8000
cd ../Research_Agent
python -m uvicorn csg.api:app --app-dir src --reload --port 8000

# Terminal 2 -- this (Outreach Agent's) backend, :8001
cd ../Outreach_Agent
python -m uvicorn outreach.api:app --app-dir src --reload --port 8001
```

Use `python -m uvicorn ...`, not the bare `uvicorn` command — on Windows, a
venv's `uvicorn.exe` launcher hardcodes an absolute path to `python.exe` at
creation time, so if a venv folder is ever moved/renamed after `pip
install`, the launcher breaks with `Fatal error in launcher: Unable to
create process...` even though the venv itself is fine. `python -m uvicorn`
runs uvicorn as a module through `python.exe` directly instead, sidestepping
the launcher entirely. Also, on Windows PowerShell (not pwsh/PowerShell 7),
`&&` is not a valid command separator — put each command on its own line, as
above, or use `;` if you want to chain them.

Running standalone this way means the Dashboard cannot reach it directly:
the Dashboard only has one backend origin (`VITE_API_URL`, see
[Dashboard/.env.example](../Dashboard/.env.example)) and appends `/research`
and `/outreach` to it, so standalone agents on separate ports need a reverse
proxy that maps those two prefixes (or just use the single-port server).
A standalone process also has **no dashboard password auth and no background
scheduler** — both live in `Server/app.py`. If the Dashboard's sidebar shows
"agent unreachable" for Outreach, this backend usually isn't running, or
`VITE_API_URL` doesn't match where it's listening.

### Adding the web UI (Dashboard, a third process)

Outreach has no frontend of its own — its pages live inside the shared
[Dashboard](../Dashboard) app. With both backends above already running:

```
# Terminal 3 -- the Dashboard frontend, http://127.0.0.1:5173
cd ../Dashboard
npm install
npm run dev
```

Open the Dashboard, go to **Outreach Agent → Campaigns**, and click into a
campaign to see the pipeline board (Needs Review → Pending → Sent → Waiting →
Replied → Booked → Failed; the Failed column holds clear rejections, and send
errors show as "Send Failed"). Cards from Sent onward are drag-and-drop between columns
(in addition to the item drawer's stage buttons — both call the same
`POST /items/{id}/stage`); that page is
[Dashboard/src/pages/outreach/CampaignDetail.tsx](../Dashboard/src/pages/outreach/CampaignDetail.tsx).

## Conversation Agent (Agent 3)

Owns the pipeline after Sent: `sent → waiting → replied → booked`, plus the
terminal `not_interested` stage (shown as "Failed" in the Dashboard) reached
when a reply is classified as a clear rejection, and the terminal `bounced`
stage (shown as "Bounced") reached when a bounce notice is classified. It
lives in [src/outreach/conversation/](src/outreach/conversation/) and runs
inside this same backend process, against this same Supabase project.

**It is off by default, per campaign.** Deploying it changes nothing until
you switch it on for a specific campaign — every existing campaign keeps
behaving exactly as before.

### Two switches, not one

| Switch | Off (default) | On |
|---|---|---|
| `enabled` | The agent does nothing at all: no inbox reads, no card moves, no sends. | Detects replies, classifies them, moves cards, drafts replies, handles follow-ups. |
| `auto_reply` | Drafts every outgoing email and waits for you to approve it. | Sends them itself. |

They are separate because "watch my inbox and keep the board current" and
"talk to my prospects unattended" are different levels of trust. **Switching
the agent on never, by itself, emails anybody** — you have to turn on
`auto_reply` as well.

### Setup

Add IMAP credentials to `.env` (see [.env.example](.env.example)) pointing at
the same mailbox your SMTP settings send *from* — that is where replies land.
For Gmail: `imap.gmail.com`, port 993, and the same **App Password** you use
for SMTP.

Then apply the schema. A fresh Supabase project gets everything from
[schema.sql](schema.sql); an existing one needs
[migrations/001_conversation_agent.sql](migrations/001_conversation_agent.sql)
pasted into the SQL editor. It is additive and re-runnable — two new tables
and three new columns, no existing table altered.

### Using it

From the Dashboard: open a campaign and flip **Conversation Agent** in the
header, then click **Check replies**. `auto_reply` is in the kebab menu.

From the CLI:

```
outreach conversation status <campaign_id>     # is it on? how is it configured?
outreach conversation enable <campaign_id>     # on, drafts only (safe default)
outreach conversation enable <campaign_id> --auto-reply   # on, and may send
outreach conversation disable <campaign_id>    # off; nothing is deleted
outreach conversation tick <campaign_id>       # run one cycle now
outreach conversation tick                     # ...for every enabled campaign
```

Reply checking can be **manual** (the button or the CLI) or **automatic**: with
`AUTO_SYNC_ENABLED=true` the Server polls the inbox on a schedule — see
[Automatic polling and follow-ups](#automatic-polling-and-follow-ups).

### What a tick actually does

1. Refuses immediately unless the agent is enabled for that campaign.
2. Loads only conversation-stage items — an item in `pending` or
   `needs_review` is never even queried, so the Outreach Agent's work is
   structurally out of reach.
3. Fetches recent mail and matches each message to an item, trying four
   strategies in order and stopping at the first hit:
   threading headers (In-Reply-To/References against the item's own
   `provider_message_id`) → the same headers against any prior *outbound*
   message on the item (so a reply to an earlier follow-up still matches) →
   sender address against the item's `to_email` → **`Reply-To`** against the
   item's `to_email`. That last one exists specifically for scheduling-tool
   notifications: a Calendly "New Event" email is From
   `notifications@calendly.com` and To the account owner — neither names the
   prospect — but Calendly puts the actual invitee's address in `Reply-To`.
4. Classifies each genuinely new message. A scheduling-tool confirmation
   (sender domain or subject shape, e.g. `notifications@calendly.com` /
   `calendar.google.com`, "New Event:", "You're scheduled") is recognized
   deterministically as `booked` before any LLM call runs — no risk of an
   LLM misreading an automated notification as a bounce or ignoring it.
   Advances the card accordingly.
5. Moves items silent for 24 hours to Waiting (exact elapsed time since
   `sent_at`, not a calendar-day boundary — see `followup_after_days` below)
   and nudges Waiting items within the follow-up caps.

### Safety properties

- **Idempotent.** Dedupe is by `UNIQUE (item_id, provider_message_id)`, so
  re-reading the same reply is normal and free — the agent deliberately does
  not trust IMAP's `\Seen` flags, which other mail clients can clobber. Tick
  as often as you like; the same email is stored once, classified once, and
  moves a card once.
- **Forward-only.** Transitions are whitelisted in
  `models.CONVERSATION_TRANSITIONS`, so a bad classification cannot move a
  card backwards, skip a stage, or resurrect a booked prospect.
- **Off means off.** `enabled` is re-read immediately before *every* send, not
  once per tick — flipping it off mid-run stops the next send.
- **No lost history.** Turning the agent off writes one boolean. Every
  message, stage and counter survives, and re-enabling resumes from recorded
  state rather than replaying it.
- **No double-processing.** An advisory lock (`conversation_locked_at`) means
  two overlapping ticks never both act on one item; a lock stranded by a
  crashed tick is reclaimable after 10 minutes.
- **Autoresponders and bounces are not replies.** Both are detected
  deterministically, before any LLM call, and neither marks the prospect as
  having engaged. An autoresponder does not move the card at all, so someone
  merely on holiday still gets their follow-up. A bounce moves the card to the
  terminal **`bounced`** stage ("Bounced" column) — a distinct delivery
  outcome from `not_interested` (the prospect declined) and from `failed`
  (our own server could not send it) — which stops follow-ups, is never
  auto-replied, and can be re-opened by a person after the address is fixed.
- **Rejections get silence.** A `not_interested` reply moves the card to
  Replied but is never answered automatically.
- **Manual control always works.** Dragging cards and the drawer's stage
  buttons stay live whether the agent is on or off, and a person's move
  always overrides the agent's. Every transition is attributed in
  `outreach_events` — `conversation_agent`, `system`, or `user`.
- **Replies actually thread.** Every reply and follow-up the agent sends
  carries real `In-Reply-To`/`References` headers against the message it's
  answering (or, for a follow-up with nothing to answer yet, against the
  original outreach send) — it lands as a reply in the prospect's mail
  client, not a new, disconnected message. See
  [channels/email.py](src/outreach/channels/email.py)'s `in_reply_to`
  parameter.

### Drafting toward a booked call

Every `interested` reply is drafted to end with either the Calendly link
(`CALENDLY_URL` in `.env`, or `personalization.calendly_url` in
`config/outreach.yaml`) or a concrete time-ask — never an open-ended "let me
know!" — because the agent's job doesn't end at a reply, it ends at a booked
call. A `booked` reply confirms warmly without renegotiating anything the
prospect already proposed. Left unconfigured, the reply asks for a few times
that work instead of linking anywhere. See
[prompts/conversation_reply.md](prompts/conversation_reply.md).

### Bookings tab

Every item in `booked`, across every campaign, also shows up on the
Dashboard's **Calendly** page (Bookings tab) — company, contact, campaign,
when it was booked, and whether the Conversation Agent or a person moved the
card (`GET /bookings`, [api.py](src/outreach/api.py)). It reads the same
`outreach_events` audit trail the item drawer does, so there's no separate
booking record to fall out of sync.

## Config

[config/outreach.yaml](config/outreach.yaml) mirrors the Research Agent's
`icp.yaml` — single source of truth for selection and sending behavior, no
code changes needed to adjust it:

- `research.api_base` — where to pull prospects from (env var
  `RESEARCH_API_BASE` overrides this).
- `research.qualified_tiers` — which Research tiers count as "qualified"
  (default `A`, `B`).
- `selection` — how `campaign create` picks the top-N.
  `require_contact_email` (default `true`) controls whether **import** honours
  Research's readiness flag. A company with no usable contact email is never
  imported either way (see "Who can be emailed").
- `sending` — `from_email`/`from_name`/`reply_to`, and `dry_run` to test the
  pipeline without spending real send quota.
- `personalization` — LLM prompt/behavior for drafting emails.
  `personalization.calendly_url` (or the `CALENDLY_URL` env var, which wins
  if both are set) is the scheduling link a Conversation Agent reply offers
  once the prospect is interested. Separate from, and independent of,
  `CALENDLY_API_TOKEN`/`CALENDLY_WEBHOOK_SIGNING_KEY` (env-only, no YAML
  equivalent) — those enable the real API/webhook integration described in
  [Calendly Integration](#calendly-integration); this is just a link in
  outbound text.
- `stages.order` — the pipeline's stage sequence (defaults to
  needs_review → pending → sent → waiting → replied → booked → not_interested
  → bounced; `failed`, the Outreach Agent's own send-error stage, is separate
  -- see `owned_by_this_agent`).
- `conversation` — the Conversation Agent's defaults for a campaign that has
  never been configured (both switches off). The live switch is per campaign
  and lives in the database, not here. `followup_after_days` (default `2`)
  is exact elapsed time since `sent_at`, not a calendar-day boundary, before a
  `sent` item moves to Waiting. See "Automatic polling and follow-ups" below
  for `followup_days` and `no_response_after_days`.

## Automatic polling and follow-ups

Every 30 minutes (configurable) the server can sync Calendly, read the inbox
once, and tick every campaign whose Conversation Agent is ON.

**Schedule**, measured from the original `sent_at` in UTC: day 0 Sent, day 2
Waiting / No Reply, day 7 follow-up #1, day 14 follow-up #2 (prompted with #1
so it differs), day 21 terminal Failed / No Response -- the terminal move
happens only if follow-up #2 was actually *sent* and there is still no reply,
booking, bounce or opt-out. Defaults live in `config/outreach.yaml`
(`conversation:`), per campaign in `conversation_settings`.

**Weekends:** a follow-up is never sent on a Saturday or Sunday. Its scheduled
moment is the original `sent_at` plus its configured day (7 for #1, 14 for #2);
if that falls on Monday to Friday (UTC) it goes out as scheduled, and if it
falls on a Saturday or Sunday it waits for the following **Tuesday** (not
Monday), at the same time of day. The time is worked out when the item is
looked at, from `sent_at`, so it also applies to items already sent when the
rule was deployed (nothing is stored or migrated). The rule is the same for both follow-ups
(`followup.followup_due_at`, `followup.weekend_adjusted`), the drawer's "next
action" time shows the Tuesday, and nothing else changes: the day-2 Waiting
move and the day-21 terminal move send nothing and keep their days, and the
cap, the 3-day spacing, the reply/booking/opt-out blocks and the
`followup_attempts` ledger apply as before. A weekday follow-up that is merely
overdue (downtime) is still picked up at the next tick, even on a weekend.
The campaign's Conversation settings footer in the Dashboard states the
schedule and this rule ("follow-ups on day 7, 14 (a Saturday or Sunday date is
moved to the following Tuesday)"); the days shown come from the campaign's own
settings.

**Switches:** `enabled` (agent on/off; off = no automated moves or messages,
manual pipeline management untouched) and `auto_reply`. Follow-ups at day 7 and
14 are always *drafted* automatically (one per number); they are *sent*
automatically only when `enabled` AND `auto_reply` are both on, otherwise a
person sends the draft like any other. A draft sent by hand counts as sent, so
the sequence (and the day-21 move) continues. There is no separate follow-up
switch.

**Safety:** a follow-up is claimed in the `followup_attempts` ledger
(`UNIQUE(item_id, followup_number)`), then item, thread, Calendly rows and the
toggle are re-read before *and after* composing. A failed inbox or stale
Calendly sync skips the whole follow-up phase. A send that fails is retried up
to 3 times; an attempt left `claimed` by a crash is never resent.

**Scheduler:** `Server/app.py` starts it only when `AUTO_SYNC_ENABLED=true`
(`AUTO_SYNC_INTERVAL_MINUTES` seeds the interval; afterwards the dashboard /
`PATCH /automation/settings` value in `automation_state` wins). All timers and
the overlap lease live in the database, so restarts neither reset nor duplicate
anything. Without the server loop use `outreach automation run-once` from any
cron, or `POST /automation/run`. `outreach automation status` /
`GET /automation/status` show last and next sync and the last error.

Automation tables and endpoints live in [src/outreach/automation/](src/outreach/automation/) — fully optional, and does not affect Conversation Agent behavior if disabled.

### What a cycle costs the database

A cycle with nothing to do is about 16 small requests, whatever the number of sent emails:

- Quality upkeep opens only campaigns that still have unsent cards, and loads only the companies whose draft needs checking.
- For each campaign with the Conversation Agent on, one overview (threads without their text, the follow-up ledger, bookings) tells which items have nothing due; those are skipped. **It decides nothing else.** An item with something due is locked, read again in full and claimed in `followup_attempts` exactly as before, so a reply, a booking or a second worker arriving mid-cycle still stops the email. If the overview cannot be read, every item is checked one by one.
- Mail already on file is recognised from the thread that was just read.

`GET /prospects` returns the table's columns, the names of the first five open roles, the hand-off decision and the assessment (`assessment=false` leaves that out), never the research record; `GET /prospects/count` is the badge. `GET /db-usage` shows requests and bytes per table. Budgets and equivalence tests: `tests/test_supabase_usage.py`. Limits and monitoring: [DEPLOYMENT.md](../DEPLOYMENT.md#supabase-usage).

## Tests

```
pytest
```

About 1,800 tests, no network (a fake in-memory PostgREST fixture in
[tests/conftest.py](tests/conftest.py) stands in for Supabase; the Calendly
suite additionally never calls `api.calendly.com` — `httpx.Client.get/post`
is monkeypatched per test; no test can reach Gemini: an autouse guard in
`tests/conftest.py` clears every provider key and replaces the client factory
with a loud failure) — the main files are listed below (not exhaustive; `tests/` is the
full set):

- [test_ingest.py](tests/test_ingest.py) — importing prospects from
  Research's API response shape; that a tier-matching company with no
  contact is excluded from both import and campaign selection outright
  (never padded into a `limit` slot, never given a `needs_review` item); the
  campaign creation always starts items in `needs_review` (never `pending`),
  whatever the address, research or draft, and never excludes a prospect; that `hiring_signal` survives
  the Research → Outreach handoff onto `ImportedProspect` (`"confirmed"` |
  `"unknown"`, see the Research Agent's `models.HiringSignal`); and that
  `qualification_failed` is set from Research's `qualification_attempt`
  field only when the latest attempt actually failed with no success since —
  never for a domain that hasn't been qualified yet, and never once a retry
  succeeds (see **Qualification status** below).
- [test_personalize.py](tests/test_personalize.py) — the tiered
  personalization strategy: `pain_summary`/`recommended_angle` (qualify
  output) → other cached research data (industry/description/open
  reqs/score explanation) via a plain LLM call → static template (with the
  reason in `DraftedMessage.failure`) — including that each tier is skipped
  once an earlier one already succeeds, that there is no web-search tier
  (the `use_web_search` parameter and its helpers are gone), and that the
  `{{open_reqs}}` prompt placeholder never reads an empty req list as
  "confirmed not hiring" when `hiring_signal == "unknown"` (see
  `personalize._render_open_reqs`).
- [test_pipeline.py](tests/test_pipeline.py) — campaign creation, sending,
  and stage transitions.
- [test_db_roundtrip.py](tests/test_db_roundtrip.py) — every model field
  survives a write/read cycle against Supabase.
- [test_draft_review.py](tests/test_draft_review.py) — editing a held draft: a personalization-failed card (the
  PathAI East Coast case) is reported personalized after a valid edit by instruction or by hand and **stays in
  `needs_review` until a person approves it**; the generic template with names filled in, unresolved
  placeholders, a one-line or empty message and a message that says nothing about the company are reported
  unresolved; the other holds are named; the edit is in the item's history; nothing is approved or sent and the
  final send check still holds.
- [test_campaign_export.py](tests/test_campaign_export.py) — the campaign Excel export: only that campaign's rows, the
  columns and their values, held reasons, no internal data, text-only cells, empty campaign, 404/500 handling, no writes.
- [test_top_n_refill_import.py](tests/test_top_n_refill_import.py) — a company a person added to a run's Top N
  is imported under that run, adds one item to an existing campaign and never a second.
- [test_redraft.py](tests/test_redraft.py) — a redraft never moves an item to
  `pending`, however good the new draft is (a person approves it); a
  `pending` item whose recipient vanished or changed still goes back to
  `needs_review`. Also asserts that neither
  redraft endpoint uses web search any more.
- [test_delete_research_run.py](tests/test_delete_research_run.py) —
  `db.delete_by_research_run`'s cascade cleanup (prospects, campaigns,
  items, events) when the Research Agent deletes a run, including the
  idempotent no-op case.

Conversation Agent (197 of the 464), all driven through two injectable seams —
a supplied batch of `InboundEmail` instead of IMAP, and a supplied clock —
so the full reply path runs with no mailbox, no LLM, and no waiting:

- [test_conversation_engine.py](tests/test_conversation_engine.py) — the
  funnel `sent → waiting → replied → booked`, the rejection funnel
  `sent → waiting → not_interested` ("Failed"), and the delivery-failure
  funnel `sent → bounced` ("Bounced"); that an autoresponder never moves a
  card and a bounce moves it to `bounced` without counting as engagement or
  being auto-replied; forward-only transitions, including that
  `not_interested` and `bounced` are terminal for the agent's own moves but
  always reopenable by a person; that a Failed item never gets an automated
  follow-up; that the original message/classification/audit trail survive a
  move to Failed; that items in `pending`/`needs_review`/`failed` are never
  even loaded; and an end-to-end regression (real classifier + real matcher,
  nothing mocked) for a Calendly "New Event" notification moving a card
  straight to `booked`.
- [test_conversation_toggle.py](tests/test_conversation_toggle.py) — OFF is a
  complete no-op (asserted as no stage write, no stored message, no send —
  not just a zeroed counter); manual moves still work while off; toggling off
  preserves all data; re-enabling does not replay history; `auto_reply` off
  drafts without sending; and flipping the switch mid-tick stops the send.
- [test_conversation_idempotency.py](tests/test_conversation_idempotency.py) —
  the same reply across five ticks yields one message, one classification,
  one card move and one send; locking is exclusive and stale locks are
  reclaimable; a lock is released even when processing raises; and the two
  agents running on one campaign never touch each other's cards.
- [test_conversation_followup.py](tests/test_conversation_followup.py) —
  follow-up timing (including the exact 24-hour boundary a brand-new
  campaign's default resolves to), the `max_followups` cap under repeated
  ticks, spacing between consecutive nudges, that a reply stops further
  follow-ups, and that a follow-up threads against the original send.
- [test_conversation_classifier.py](tests/test_conversation_classifier.py) —
  deterministic bounce/auto-reply/booking-confirmation detection (never
  reaching the LLM for any of the three), intent parsing, degradation to
  `unclear` when no LLM is available, quoted-text stripping, all four
  matching strategies (including `Reply-To`-only matches and that it's only
  tried after sender-address matching fails), and raw RFC 822 parsing
  (including the `Reply-To` header).
- [test_conversation_api.py](tests/test_conversation_api.py) — that the
  routes are actually mounted on the Outreach Agent's app (every other test
  calls the engine directly, so only this catches a wiring mistake), that a
  partial settings update preserves the other fields, that a tick on a
  disabled campaign is a 200 no-op rather than an error, that a draft can be
  approved and sent while the agent is off, drafting/revising/redrafting a
  reply on demand, and that the Outreach Agent's own routes still behave
  exactly as before.
- [test_conversation_quoting.py](tests/test_conversation_quoting.py) —
  stripping quoted history from a reply for both the classifier's LLM input
  and the API's display output, including real Gmail CRLF line endings.
- [test_conversation_responder.py](tests/test_conversation_responder.py) —
  composing and revising reply/follow-up drafts, and that a stored draft's
  own `in_reply_to` is forwarded to the actual send call when approved.
- [test_email_channel.py](tests/test_email_channel.py) — that `send()` only
  sets threading headers when `in_reply_to` is given, and sets them
  correctly when it is.
- [test_llm.py](tests/test_llm.py) — `outreach.llm`, the single Gemini access
  point: failure-code mapping (auth, daily quota vs per-minute limit, 5xx and
  connection errors, empty and bad requests), the one-retry / 10 s cap policy
  and the calls that are never retried, key and token redaction (no key,
  prompt or raw exception text in results, logs or events), isolation between
  concurrent requests, that `GEMINI_API_KEY_2`/`_3` and other providers' keys
  are never used, a source scan that no other provider or `use_web_search`
  remains, and that the conftest guard really fails a stray live call.
- [test_llm_workflow.py](tests/test_llm_workflow.py) — failures made visible
  through the existing workflow: the `draft_failed` event and `draft_failure`
  on the board and in redraft responses, the named reason in revise/reply 502s,
  the Conversation Agent's classification and follow-up failures (unchanged
  `unclear` handling and stage, a follow-up outage releasing its claim
  without using up attempts), and that no failure path reaches `pending`.
- [test_positioning.py](tests/test_positioning.py) — the CSG positioning guide: the shipped file validates and confirms only the
  identity claim, nothing is authored (every other claim names where its wording came from), malformed guides are refused,
  `select_angle`, unconfirmed-service and banned-claim detection.
- [test_context.py](tests/test_context.py) — the fact sheet: facts need a source link, role ranking and de-duplication,
  excerpt cleaning, size caps, analyst notes never counting as support, unknown hiring data, first name.
- [test_draft_quality.py](tests/test_draft_quality.py) — one table-driven case per quality check (and a case that must *not*
  fire), the campaign repetition checks including legitimate similarities, thresholds from config.
- [test_drafting_v2.py](tests/test_drafting_v2.py) — the v2 pipeline with the model stubbed: what the prompt contains (and never
  contains), code-built greeting and signature, structured and legacy answers, the one-repair rule, style rotation, v1 rollback,
  revision (notes, unsupported additions never applied).
- [test_quality_workflow.py](tests/test_quality_workflow.py) — the same through the real workflow: creation, the board, redraft,
  bulk redraft, revise and manual save, and that a check never approves, holds, blocks or sends anything.
- [test_bookings.py](tests/test_bookings.py) — `GET /bookings`: pooling
  across campaigns, excluding every non-`booked` stage, stable sort order
  (including a same-microsecond tie on Windows), and the Calendly link
  included on each row.

### Feedback Learning Agent (110 of the 724)

Data-driven pattern detection without ML or causal claims, fed back into future drafts.

- [test_learning_diffing.py](tests/test_learning_diffing.py) — pure, rule-based
  diffs (subject/opening/CTA-before-signature/length/sentences/personalization/
  formatting), no LLM, no DB.
- [test_learning_db.py](tests/test_learning_db.py) — round-trip insert/list/get
  for the 3 new tables (draft_versions, learning_insights, learning_events).
- [test_learning_hooks.py](tests/test_learning_hooks.py) — snapshot writes at
  each `/revise`, `/redraft`, `/redraft-generic`, and conversation-reply hook
  point; idempotency (two revises → two distinct rows).
- [test_learning_failure_isolation.py](tests/test_learning_failure_isolation.py) —
  the critical spec requirement: learning layer failures never block drafting,
  sending, or conversation behavior.
- [test_learning_engine.py](tests/test_learning_engine.py) — confidence scoring
  (two gates: sample size + effect size; never "active" below 20 emails with 1.5pp
  difference); insight recomputation; state-transition history.
- [test_learning_performance.py](tests/test_learning_performance.py) — before/after
  windowing, campaign comparison, follow-up buckets; explicit "Not enough data yet"
  rather than fabricated metrics.
- [test_learning_routes.py](tests/test_learning_routes.py) — all 9 `/learning/*`
  endpoints.
- [test_learning_malformed_data.py](tests/test_learning_malformed_data.py) —
  None/empty text, missing outcome joins, empty tables.
- [test_learning_fixtures.py](tests/test_learning_fixtures.py) — deterministic
  synthetic dataset (120+ emails with exact 50% vs 5% reply rate gap; n=6 samples
  must not create active insight; 30-edit fixture with exact 73% shorten-CTA
  pattern).

### Campaign-Level Optimization (41 of the 724)

Independent sibling layer to the Feedback Learning Agent above — compares whole
campaigns/strategies against each other rather than diffing single edits.

- [test_optimization_strategy.py](tests/test_optimization_strategy.py) —
  rule-based strategy classification (length bucket, subject/opening/CTA
  style, personalization level, email style) from stored subject/body text,
  no LLM, no DB.
- [test_optimization_engine.py](tests/test_optimization_engine.py) —
  dimension-comparison insight computation; confidence gating shared with the
  Learning Agent's exact thresholds; global vs. segmented (ICP tier/industry)
  computation staying independent of each other; metric fallback
  (booking → positive-reply → reply rate) when booked events are too sparse
  to support a booking-rate claim.
- [test_optimization_tracking.py](tests/test_optimization_tracking.py) —
  recommendation-adoption outcome reporting: insufficient-data states when no
  adoption is recorded or either side of the comparison is too small, and
  that a real comparison always carries the `causality_note` disclaimer.
- [test_optimization_routes.py](tests/test_optimization_routes.py) — all
  `/optimization/*` endpoints, including that the one write endpoint
  (`POST /optimization/adoptions`) 404s against a nonexistent campaign.
- [test_optimization_failure_isolation.py](tests/test_optimization_failure_isolation.py) —
  the same critical spec requirement as the Learning Agent's own isolation
  test: optimization layer failures never block drafting, sending, or any
  other existing behavior.
- [test_optimization_fixtures.py](tests/test_optimization_fixtures.py) —
  deterministic synthetic dataset exercising the segmentation and
  confidence-gating logic end to end.

### Calendly Integration

- [test_calendly_client.py](tests/test_calendly_client.py) — the httpx
  wrapper's request shaping (filters, pagination token passthrough, UUID
  extraction from a full resource URI), cancellation request shaping
  (`POST /scheduled_events/{uuid}/cancellation`, with and without a reason),
  and error handling for an unset token, an unreachable API, and a 4xx/5xx
  status.
- [test_calendly_webhook_verify.py](tests/test_calendly_webhook_verify.py) —
  HMAC-SHA256 signature verification: a valid signature passes; a missing
  header, missing signing key, wrong key, tampered body, stale timestamp
  (replay), and malformed header/timestamp are all rejected; plus payload
  normalization for `invitee.created`/`invitee.canceled`.
- [test_calendly_sync.py](tests/test_calendly_sync.py) — prospect matching by
  invitee email (case-insensitive, most-recent-send tiebreak across
  campaigns, no match still recorded not discarded); idempotent
  create/update on repeated `apply_event` calls for the same `event_uri` (no
  duplicate rows, no redundant stage-change event on an already-`booked`
  item); cancellation reverting a `booked` item to `waiting` (and being a
  no-op on a non-booked item); `run_sync`'s full pagination loop across
  multiple pages; graceful (not exception-raising) reporting when
  `CALENDLY_API_TOKEN` is unset; webhook ingestion for both handled and
  unrecognized event types, and duplicate-delivery idempotency;
  `cancel_booking` — cancels in Calendly before touching the local row,
  reverts a matched item's stage, raises for an unknown/already-canceled
  event or a missing token, and leaves the local row untouched if the
  Calendly API call itself fails.
- [test_calendly_routes.py](tests/test_calendly_routes.py) — `POST
  /calendly/webhook` end to end against the real signature header (missing,
  bad, and valid signatures), matched and unmatched bookings, cancellation
  handling, and ignoring an unhandled event type without erroring; `POST
  /calendly/sync` and `GET /calendly/status`; `POST /calendly/events/cancel`
  end to end (cancels and reverts stage, 404 for an unknown event, 502 on a
  Calendly API failure).
- [test_bookings.py](tests/test_bookings.py) (extended) — a matched
  `calendly_events` row enriching a booking entry with real join
  link/meeting time; an unmatched Calendly booking still appearing on the
  page; and, critically, that a booking with **no** `calendly_events` row at
  all (the pre-existing classifier-only path) is completely unchanged —
  falls back to the shared account-wide `calendly_url` exactly as before.

### Automation and follow-ups (94 of the 724)

- [test_automation_runner.py](tests/test_automation_runner.py),
  [test_automation_api.py](tests/test_automation_api.py),
  [test_automation_followups.py](tests/test_automation_followups.py),
  [test_followup_schedule.py](tests/test_followup_schedule.py),
  [test_followup_weekends.py](tests/test_followup_weekends.py) (the Saturday/Sunday-to-Tuesday rule for both follow-ups),
  [test_inbox_since.py](tests/test_inbox_since.py) — the DB-leased polling
  cycle (no overlap, failure backoff, skip-on-failed-read), the
  `/automation/*` routes and settings clamping, the day-2/7/14/21 follow-up
  schedule and ledger claims, and incremental inbox reads.

### Analytics Dashboard (29 of the 724)

- [test_analytics_v2.py](tests/test_analytics_v2.py) — per-sender and
  per-campaign metrics with multiple sending accounts; legacy (null sender)
  handling; rate math with zero-division safety; positive-reply and booking
  attribution; unmatched Calendly bookings excluded from campaign/sender but
  counted in overall; follow-ups counted correctly; combined filters
  (sender+campaign+date range); idle campaigns listed with zeros and stage
  counts; legacy sends attributed to the sole configured account; the prospect
  drill-down listing unsent items; insufficient-data flagging below minimum
  sample; paginated fetch for >1000-row result sets; and that analytics
  failures never block any other Outreach behavior.

## Feedback Learning Agent

The Learning Agent observes everything: captures AI-original vs. human-edited
drafts, tracks performance (reply rates, positive replies, bookings), and learns
explainable patterns (never causal claims). Insights feed back into future drafts
as structured guidance. Fully additive — if it fails, the pipeline works normally.

### How it works

1. **Observe drafts** — every `/revise`, `/redraft`, `/redraft-generic`, and
   conversation-reply operation snapshots before/after subject+body, computes
   observable diffs (subject changed, opening changed, CTA shortened, length
   delta, personalization added/removed, formatting changed), and stores them.
2. **Track outcomes** — reads existing `outreach_items` and `conversation_messages`
   to determine reply/positive-reply/booking outcomes per draft.
3. **Learn patterns** — runs a fixed catalog of detectors on-demand (no background
   job): "shorter CTAs → higher reply rate," "more personalization → more
   bookings," "human editors shorten CTAs 72% of the time," etc.
4. **Gate with confidence** — patterns only become "active" when sample size ≥20
   AND group-size-adjusted effect size ≥1.5pp. Five emails never create a
   high-confidence rule.
5. **Feed insights to new drafts** — when generating a new draft, retrieves active
   insights and injects them as structured prompt context (never hard-coded
   sentences, never auto-apply anything).

### Setup

No additional setup beyond the main Outreach schema. New Learning Agent tables are
in [schema.sql](schema.sql); the migration [005_learning_agent.sql](migrations/005_learning_agent.sql)
is idempotent. Once applied, the agent observes drafts automatically and exposes
9 read-only `/learning/*` endpoints. The Dashboard's **Learning & Optimization**
tab (Outreach section) displays overview, performance metrics, detected patterns,
human-edit trends, campaign comparison, and clickable drill-down.

### Using it

No CLI commands — the agent works silently in the background. Access insights via:
- Dashboard: **Outreach Agent → Learning & Optimization** tab (requires at least
  one draft to have been created/edited).
- API: `GET /learning/overview`, `GET /learning/insights`, `GET /learning/performance/*`,
  `GET /learning/human-edits`, etc. (see [src/outreach/learning/routes.py](src/outreach/learning/routes.py)).

### Human feedback: the email lifecycle, examples and the learning loop (migration 017)

What the loop does, stated plainly: a person edits an email -> **both texts are kept** -> recurring editing habits and
sent-email outcomes are **analysed behind sample-size gates** -> a few **active insights and human-written examples are
put into the next Gemini prompt** -> a **usage log** records that they reached it. Each stage reports on the Dashboard
(Learning & Optimization -> **Feedback Pipeline**) whether it is working yet; none claims more than the data supports.

**Capture** (`learning/snapshots.py`, table `draft_snapshots`, append-only). One snapshot per version of an item's text:

| kind | when it is written |
|---|---|
| `ai_draft` | campaign creation, a redraft, the quality gate's one redraft, a send-time draft |
| `revision` | `/items/{id}/revise` (the model's rewrite following a person's instruction) |
| `human_edit` | `/items/{id}/draft` and `/items/{id}/contact` with text (the text exactly as typed) |
| `system_edit` | code changed only the greeting after a recipient change |
| `approved` | `POST /items/{id}/approve` |
| `sent` | right after a successful send: exactly the subject and body that left |

Snapshots keep the campaign, company, recipient and contact. Nothing overwrites a snapshot; a row identical to the
item's latest one is not written twice. A card edited before snapshots existed has its stored text kept first (as the
AI draft it was, or as `original_ai_available = false` when it was already a person's text) -- an original is never
reconstructed. **Failures are never silent**: a capture error is logged with its traceback, kept as a
`learning_capture_failed` audit event on the item and counted on the Learning page; it never blocks the edit, approval
or send. Before migration 017 is applied the same code logs one warning and records nothing.

The earlier bug: `DraftSource` had no `"manual"`, so every typed edit raised a validation error that a bare
`except: pass` swallowed. It is fixed, tested, and the `pass` blocks are gone.

**Outcomes** (`learning/outcomes.py`). Only a **sent** email has an outcome, and only one sent at least
`MATURITY_DAYS` (7) ago enters a rate; an unsent or newer email is never a "non-reply". A card in a reply stage counts as
answered even when the reply was never read into `conversation_messages`. The built-in test campaign is never evidence.

**Analysis** (`learning/style.py`, `edit_insights.py`, `engine.py`). Observable features only (length, opening, ask,
personalization tokens, CSG pitch, tone markers, sign-off). *Editing habits* compare the first AI draft with the person's
version: active at >= 20 compared edits and >= 30% of them. *Outcome insights* (edited vs unedited, with vs without a
habit) need >= 10 mature sent emails per group and the engine's 1.5-point effect gate, and are worded as observed
differences, never causes. With too little data they stay `insufficient_data` and are not injected.

**Prompts** (`learning/context.py`, `examples.py`, `usage.py`). Up to five active insights, each stated with its direction
and evidence, plus at most `personalization.learning.examples.max` (default 2, cap 3) **human-written examples** chosen
for relevance (tier, industry, contact role; a recorded positive reply ranks first; being sent or approved never does).
Only emails a person typed qualify; declined, failed, model-replaced, too-short and placeholder emails are excluded, as
is any example whose CSG claims the positioning guide has not confirmed. Examples are redacted before they reach the prompt
(company, contact, links, addresses, numbers, mid-sentence proper nouns), never come from the company being written to,
and carry the outcome on record ("approved, not sent yet (style only)"). The company's own fact sheet stays the only source
of facts. After drafting, a draft that names another example company/contact or repeats 10+ words of an example gets an
`example_copied` error and goes through the ordinary repair attempt. `learning_prompt_uses` logs which insights and examples
were included ("included in N prompts" -- it does not claim they changed the email).

**Existing hand-written emails** (`outreach learning backfill`). Dry run by default; `--apply` (after migration 017) writes
only new `draft_snapshots` rows: a `human_edit` snapshot of the text each `manual_edit` item holds, plus `approved` / `sent`
snapshots where the audit trail proves them and no later edit could have changed the text, and `ai_draft` + `sent` for
unedited AI emails that were sent (the comparison group). It invents no original AI drafts, writes no outcome, and never
touches an item, stage, recipient or schedule. Pending emails become style examples only.

Apply [017_draft_snapshots.sql](migrations/017_draft_snapshots.sql) once in the Outreach Supabase project (it is additive and
safe to re-run; a deploy never applies it). Read-only views: `GET /learning/feedback/{overview,items,items/{id},patterns,
examples,examples/{id}/preview,prompt-usage}`.

## Campaign-Level Optimization

An independent sibling layer to the Feedback Learning Agent above — same
evidence-gated, no-causal-claims philosophy, extended from single-edit diffs up
to whole-campaign and strategy-level comparisons. It runs inside this same
backend process and Supabase project, reusing the Learning Agent's
`draft_versions` for style evidence, but it does **not** modify, subclass, or
route through anything in [src/outreach/learning/](src/outreach/learning/) —
each layer can be removed independently without affecting the other. See
[src/outreach/optimization/\_\_init\_\_.py](src/outreach/optimization/__init__.py)
for the full module map and invariants.

### How it works

1. **Extract strategy** — every sent item's stored subject/body is classified,
   on-demand and rule-based (no LLM), into `length_bucket`, `subject_style`,
   `opening_style`, `cta_style`, `personalization_level`, `email_style`. This
   covers every sent item, not just ones a human later edited — the one signal
   source the Learning Agent's edit-diffing alone can't produce.
2. **Compare dimensions** — splits sent items into two comparable groups per
   dimension (e.g. direct vs. soft CTA, short vs. long) and compares reply,
   positive-reply, booking, and no-reply rates, picking whichever metric the
   data can actually support as the headline number.
3. **Segment by ICP** — every dimension is compared both globally and within
   every ICP segment (`prospects.tier`, `prospects.industry`) that
   independently has enough evidence — a segment's pattern is never inferred
   from the global number, or vice versa.
4. **Gate with confidence** — reuses the Learning Agent's exact thresholds
   (imported, not re-declared): sample size ≥20, effect size ≥1.5pp. A
   pattern with too little evidence stays `insufficient_data`, never a
   fabricated `low`.
5. **Feed guidance to new drafts** — active insights are appended to campaign/
   draft prompts as a short bullet-list blurb, independently of (never merged
   with) the Learning Agent's own blurb.
6. **Track adoption** — a person can explicitly mark a campaign as "built
   following pattern X" (`POST /optimization/adoptions`); the outcome endpoint
   then reports that campaign's observed rates next to all other campaigns',
   always labeled an observed association, never a proven cause.

### Setup

No additional setup beyond the main Outreach schema. New tables are in
[schema.sql](schema.sql); the migration
[006_campaign_optimization.sql](migrations/006_campaign_optimization.sql) is
idempotent and purely additive — both new tables only reference `campaigns`,
never the reverse, so they can be dropped cleanly if this layer is ever
removed. Once applied, the layer observes automatically and exposes read-only
`/optimization/*` endpoints (plus the one opt-in adoption-recording write).
The Dashboard's Learning & Optimization tab's **Strategy Insights** and
**Adoption Tracking** sections display it.

### Using it

No CLI commands. Access via:
- Dashboard: **Outreach Agent → Learning & Optimization → Strategy Insights /
  Adoption Tracking**.
- API: `GET /optimization/overview`, `/insights`, `/insights/{pattern_key}`,
  `/recommendations`, `/adoptions`, `/adoptions/{pattern_key}/outcome`, and
  `POST /optimization/adoptions` (see
  [src/outreach/optimization/routes.py](src/outreach/optimization/routes.py)).

## Analytics Dashboard

A real-time, multi-account, multi-campaign, drill-down analytics dashboard
showing email and campaign performance by sending account, campaign, and
individual prospect. Visible in the Dashboard's **Outreach Agent → Analytics**
page.

### Tabs and metrics

- **Overview**: key metrics (prospects in scope, messages sent, reply rate,
  booking rate, failure rate), pipeline funnel by stage, personalization source
  distribution, prospect tier mix, and sends over time — filters by account and
  campaign. The date range defaults to **All time**.
- **Email Accounts**: per-sender metrics and trends — reply rate, booking rate,
  failure rate across each sending account, with comparison to the overall
  average.
- **Campaigns**: **every** campaign is listed, including ones with no activity
  (shown as 0), with prospects, manual review, pending, sent, send failed, no
  reply, replied, not interested, positive replies, follow-ups, bookings, and
  reply / positive-reply / booking rates, plus a stacked "Pipeline by campaign"
  chart. Stage columns are the *current* pipeline state and ignore the date
  range; sent, reply, booking and rate columns cover items *sent* in the range.
  The table ignores the campaign filter (so campaigns stay comparable) but
  respects the account filter; clicking a campaign drills into its prospects,
  including not-yet-sent ones.
- **Bookings**: booked prospects across all campaigns with sender, campaign,
  contact, and booking time, with All/Upcoming/Past filter tabs.

Every number carries numerator/denominator; rates always show an insufficient
data flag (`insufficient_data: true`) when a sample is too small to trust
(<20 sends per group).

### Attribution

Sender email is recorded per send (`outreach_items.sender_email`) at the time
an email is sent, stamped from the account actually used. All metrics group by
this recorded sender. Follow-ups and replies inherit the item's sender. A
backfill migration (`014b_backfill_sender_email.sql`) is available if the
system started with a single sending account. Run it once, and only after
confirming every historical send came from `OUTREACH_FROM_EMAIL`; otherwise
leave it.

Read-time fallback (no DB write): while exactly one sending account is
configured, items with no recorded sender are attributed to that account, so
"Unknown / legacy" does not appear as a sender. Once a second account is
configured, such items show as "Unknown / legacy" again, since the real sender
can't be known. Items that already have a `sender_email` always keep it.

Calendly bookings are matched to items by invitee email (case-insensitive,
most-recent-send tiebreak across campaigns). Unmatched Calendly bookings appear
in the Bookings tab but do not contribute to campaign or sender metrics.

### Adding more sending accounts

The account in `OUTREACH_FROM_EMAIL` / `SMTP_*` / `IMAP_*` is the default.
Extra accounts are listed in `config/outreach.yaml` and get their secrets from
prefixed env vars:

```yaml
sending:
  accounts:
    - from_email: sales2@example.com
      from_name: Alex at CSG        # optional, defaults to the default account's
      env_prefix: SENDER2
```

```
SENDER2_SMTP_USERNAME=sales2@example.com
SENDER2_SMTP_PASSWORD=app-password
# Optional; host/port fall back to the default account's SMTP_*/IMAP_* values:
# SENDER2_SMTP_HOST, SENDER2_SMTP_PORT,
# SENDER2_IMAP_USERNAME, SENDER2_IMAP_PASSWORD, SENDER2_IMAP_HOST, SENDER2_IMAP_PORT
```

An entry without `from_email` or `env_prefix`, or one that duplicates an
existing address, is ignored. `sending.reply_to` applies to the default account
only. New accounts show up in the Analytics filters automatically.

### Setup

No additional setup beyond the Outreach schema. The read-only endpoints
`GET /analytics/v2/summary` and `GET /analytics/v2/prospects` (filters:
`sender`, `campaign_id`, `date_from`, `date_to`) live in
[src/outreach/analytics/](src/outreach/analytics/); the original
`GET /analytics` is unchanged. The schema is in
[schema.sql](schema.sql); apply [migrations/014_sender_email.sql](migrations/014_sender_email.sql)
to stamp sender attribution on existing deployments (already in schema.sql for
fresh projects).

## Calendly Integration

A real Calendly API integration for the Dashboard's Calendly page (Bookings
tab), layered on top of (not replacing) the pre-existing classifier-only
booking detection — see
[src/outreach/calendly/\_\_init\_\_.py](src/outreach/calendly/__init__.py)
for the full module map. Optional: with no `CALENDLY_API_TOKEN` configured,
the Bookings tab behaves exactly as it always did.

### How it works

1. **Webhook receiver** — `POST /calendly/webhook` accepts Calendly's
   `invitee.created`/`invitee.canceled` deliveries. Every request is verified
   against the `Calendly-Webhook-Signature` header (HMAC-SHA256 over
   `{timestamp}.{raw body}`, constant-time compared, with a 5-minute
   staleness tolerance against replay) before the body is even parsed — an
   unverified request is rejected with 401 and never written anywhere. See
   [calendly/webhook.py](src/outreach/calendly/webhook.py).
2. **API sync (backfill)** — `POST /calendly/sync` (or `outreach calendly
   sync`) paginates `GET /scheduled_events` for the whole account over a
   configurable lookback window (default 90 days), fetching each event's
   invitees, for bookings made before a webhook subscription existed or made
   through any channel a webhook delivery might have missed. See
   [calendly/sync.py](src/outreach/calendly/sync.py).
3. **Prospect matching** — both paths match a booking to a pipeline item by
   invitee email against `outreach_items.to_email` (the address outreach was
   actually sent to — a stronger signal than the cached prospect's
   `contact_email`, which can drift). The same-person-in-multiple-campaigns
   tiebreak matches `conversation/matcher.py`'s own address strategies: most
   recently sent wins. **A booking with no matching item still appears** on
   the Bookings tab (`matched: false`, no item/campaign), never discarded.
4. **Stage sync** — a matched, active booking moves the item to `booked`
   (any live conversation stage → booked); a matched cancellation reverts a
   `booked` item to `waiting` (the meeting fell through, but the
   conversation is still live) — something the classifier-only path could
   never do, since it has no way to learn a booking was later canceled. Both
   go through the same `db.set_stage` audit-trail path every other stage
   move uses, with a new actor, `"calendly"`, so the drawer/Bookings tab can
   always tell a Calendly-confirmed move apart from a classified-reply move
   or a person's manual override. See `calendly/sync.py`'s `_sync_item_stage`.
5. **Idempotency** — both the webhook and the sync path funnel through the
   same `apply_event()`, upserting one `calendly_events` row keyed on
   Calendly's own `event_uri`. A sync re-run or a webhook retry/re-delivery
   updates that one row (e.g. `active` → `canceled`) rather than duplicating
   it or re-advancing an already-`booked` item a second time.
6. **Canceling a booking** — the Bookings tab's "Cancel booking" action,
   `POST /calendly/events/cancel` (`{event_uri, reason?}`), cancels the event
   in Calendly itself (`POST /scheduled_events/{uuid}/cancellation`) — not a
   local row delete, which would desync from Calendly and silently
   reappear on the next sync/webhook — then applies the same
   status-flip/stage-revert path a real `invitee.canceled` webhook would
   (see `calendly/sync.py`'s `cancel_booking`). If the Calendly API call
   itself fails, the local row is left untouched so a failed cancel never
   lies about the booking's real status; 404 if the event isn't known
   locally or is already canceled, 502 on a Calendly API failure.
7. **Deleting a booking** — the Bookings tab's "Delete" action (available on
   any booking, any status), `POST /calendly/events/delete`
   (`{event_uri}`), permanently removes the local `calendly_events` row so
   it stops appearing anywhere in the dashboard. If the event is still
   active/upcoming on Calendly, it's canceled there first (same call as
   above); a past or already-canceled event has nothing left to cancel, so
   that step is skipped. Unlike cancel, this never leaves a row behind, and
   it never touches the matched pipeline item (only unlinked, never
   deleted) — see `calendly/sync.py`'s `delete_booking`.

### Setup

1. Create a Calendly Personal Access Token (Integrations → API & Webhooks)
   with at least `scheduled_events:read`, and set `CALENDLY_API_TOKEN` in
   `.env` — see [.env.example](.env.example). Add `scheduled_events:write`
   too if you want the Bookings tab's per-row cancel/delete actions to
   work — without it, `POST /calendly/events/cancel` (or `/delete` when the
   event is still active) fails with a 502 ("Insufficient scope") that names
   the exact scope to add; sync/viewing is unaffected either way.
2. Run [migrations/008_calendly_integration.sql](migrations/008_calendly_integration.sql)
   against an existing project (a fresh project's `schema.sql` already has
   it) — purely additive, one new table (`calendly_events`), safe to re-run.
3. Optional, for live updates instead of only manual/scheduled syncs: run
   `outreach calendly register-webhook https://your-public-host/calendly/webhook`
   (needs the token's `webhooks:write` scope). `/calendly/webhook` works at
   that root path whether this agent is running standalone or through the
   [single-port server](../Server) — the server keeps a root alias for it
   alongside its own `/outreach/calendly/webhook`, so no change is needed
   here either way. **Save the printed `signing_key` immediately** as
   `CALENDLY_WEBHOOK_SIGNING_KEY` in `.env` — Calendly returns it exactly
   once and never shows it again.
4. Without step 3, `POST /calendly/sync` (or the Bookings tab's "Sync
   Calendly" button, or `outreach calendly sync`) is still a complete,
   correct way to keep the page current — just not real-time.

### Using it

- Dashboard: **Outreach Agent → Calendly → Bookings tab → Sync Calendly**
  button; matched and unmatched bookings both appear in the same table. The
  **Event Types** tab on the same page shows the account's meeting types and
  availability (view-only) and lets you generate one-off scheduling links.
- CLI: `outreach calendly register-webhook <url>`, `outreach calendly sync
  [--lookback-days N]`.
- API: `POST /calendly/webhook` (Calendly calls this, not the Dashboard),
  `POST /calendly/sync`, `GET /calendly/status` (see
  [src/outreach/calendly/routes.py](src/outreach/calendly/routes.py)).
  `GET /bookings` is extended (not replaced) to merge in any matched
  `calendly_events` row's real join link/meeting time, and to list unmatched
  Calendly bookings alongside pipeline-matched ones.

**Deleted bookings stay deleted.** The Bookings page's Delete action (any
status) records a tombstone in `calendly_deleted_events` before removing the
row; manual/scheduled sync and webhooks skip tombstoned event URIs (counted as
`ignored` in the sync result). Requires migration
[015_calendly_deleted_events.sql](migrations/015_calendly_deleted_events.sql)
(also in `schema.sql`) — without the table, delete fails rather than silently
allowing the event to come back. If the deleted booking was the only active
one behind a `booked` item, that item moves back to `waiting` so no ghost row
stays in Bookings.

## Known limitations

- **Automatic polling is opt-in and Server-only.** It runs only when
  `AUTO_SYNC_ENABLED=true` under `Server/app.py`; a standalone Outreach
  process (or the Vercel multi-service deployment) has no scheduler, so reply
  checking there stays manual (button, `outreach conversation tick`,
  `outreach automation run-once` from a cron, or `POST /automation/run`).
- **Email only.** The Conversation Agent reads and replies over IMAP/SMTP.
  LinkedIn and other channels are not handled.
- **Meeting detection has two independent paths, not fully unified.** A
  `booked` classification still comes from either the reply's wording (a
  prospect proposing a time in prose) or recognizing a scheduling tool's own
  confirmation email by sender/subject shape, exactly as before — see
  [conversation/classifier.py](src/outreach/conversation/classifier.py). On
  top of that, a real Calendly integration
  ([src/outreach/calendly/](src/outreach/calendly/)) now exists: a
  `POST /calendly/webhook` receiver (signature-verified) and a
  `POST /calendly/sync` backfill pull against Calendly's own API, both
  matching bookings to pipeline items by invitee email and moving/reverting
  the `booked` stage from real calendar fact (including catching
  cancellations, which the email-heuristic path cannot). The two paths do
  not know about each other — a booking either classifier-detected or
  Calendly-confirmed both just land on `booked`, and the Bookings tab shows
  whichever data is available (the real per-booking join link/time when a
  `calendly_events` row is matched, the shared account-wide scheduling link
  otherwise). Setup (API token, optional webhook registration via
  `outreach calendly register-webhook`) is required for the new path; without
  it the page behaves exactly as before.
- Sending real email requires a working SMTP relay and, for Gmail
  specifically, an App Password rather than the account password. A message
  that sends successfully can still land in spam if the From domain's
  SPF/DKIM records don't authorize the relay you're sending through — see
  [channels/email.py](src/outreach/channels/email.py).
- **`POST /campaigns` has no server-side "one campaign per run" guard** — see
  the note near the top of this README. Today's callers (the Dashboard form,
  and the Research Agent's automatic hand-off) each only call it once per
  run in practice, so this has not been a live problem, but nothing in this
  codebase actually prevents a duplicate.
- **Learning and Optimization insight recomputation are synchronous
  per-request.** Acceptable at current volumes but could move to frontend
  caching or event-driven if `draft_versions`/`outreach_items` grow very
  large. Confidence thresholds and the minimum-evidence gate are tunable
  constants in [src/outreach/learning/engine.py](src/outreach/learning/engine.py)
  (Optimization imports the same ones — see
  [src/outreach/optimization/engine.py](src/outreach/optimization/engine.py) —
  rather than declaring a separate, looser bar), not yet exposed as config.
- **Optimization segmentation is fixed to two ICP dimensions.** Only
  `prospects.tier` and `prospects.industry` are enumerable segments today
  ([src/outreach/optimization/engine.py](src/outreach/optimization/engine.py)'s
  `SEGMENT_DIMENSIONS`) — adding a new segment axis means adding it there
  explicitly, not something the data auto-discovers.
- **Adoption-outcome comparisons are not controlled experiments.** Campaigns
  are chosen by whoever creates them, not randomly assigned to a strategy, so
  every reported before/after or adopting-vs-other comparison is an observed
  association only — other differences between campaigns (timing, ICP mix,
  sender, follow-up cadence) are not accounted for. Every such response
  includes an explicit `causality_note` saying so.

## Which openings a draft may be about

Only technology openings are offered to a draft, the fallback template or a reply (`context.is_relevant`):

* a clear technical title (following the technical practice areas in Research's `icp.yaml`) counts, unless its job
  description asks for selling and no technical work;
* a mixed or unclear title (Revenue Systems Manager, GTM Engineer, Salesforce Administrator, Solutions Consultant)
  counts only when the description asks for at least three kinds of technical work, more than it asks for selling.
  Without a description it does not count;
* sales, recruiting, marketing, legal, finance and non-software engineering titles never count.

The opening named in Research's qualification leads the list. A draft about hiring outside technology fails the
quality check (`irrelevant_role`), and one that claims hiring is hard or slow fails `generic_speculation`; both are
held in Manual Review.

## Spending limit

`OUTREACH_GEMINI_DAILY_MAX_USD` (unset: none) stops drafting, repair and reply requests for the rest of the UTC day
once the estimated spend reaches it. The draft falls back to the template with the reason `budget_exhausted`.
