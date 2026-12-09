# Follow-up: independent re-ground and stricter page verification (2026-12-09)

Local, uncommitted work that answers the two main defects found by the capped live validation in
`final_test_recovery_2026-12-06.md` (candidates were never re-asked; four page-verified claims were
weak). No Gemini or Hunter request was made while implementing or testing this. Nothing was committed,
pushed, deployed or migrated, and no scoring formula, qualification criterion, Outreach code or production
record was touched.

## 1. What changed and why

| Area | Change | Files |
|---|---|---|
| Re-ground | One independent, targeted Gemini request for a stage whose answer was ungrounded and whose candidates neither the cited page nor the company's own site could confirm | `csg/reground.py` (new), `discovery/research.py`, `recovery.py` |
| Gap question | A field that was re-asked independently is not asked a third time by the gap call | `discovery/research.py` (`_gap_fill_fields`) |
| Page verification | Descriptive claims must be stated as that field, about the company, and recently; footnotes, corrupted text and old or undated documents leave the claim a candidate | `recovery.py`, `freshness.py` (one optional argument) |
| Dossier / Dashboard | The second answer is shown beside the first candidate; a field accepted by the second search says so | `dossier.py`, `Dashboard/src/agents/research.ts`, `Dashboard/src/components/ResearchDossier.tsx` |
| Version | `ENRICH_REQUEST_VERSION` is now `2026-12-site-first-recovery-v6` (v5 was never deployed) | `discovery/research.py` |
| Test tooling | Harness takes `--per-company` and reports the re-ask per company | `scripts/live_validation_final_test.py` |

New switches: `RESEARCH_REGROUND` (default on) and `RESEARCH_REGROUND_MAX_CALLS` (default 2 per company, 0 turns
it off).

## 2. How the targeted re-ground works

**Eligible.** A stage (identity, financials, profile, market) is eligible only if all hold:

1. Its reply carried no grounding metadata (the stage is in `_grounding.unavailable_stages`).
2. It still has unresolved candidates after the page and own-site checks ran. A site that was read and could
   not confirm them, and a site that could not be read, both count as "the company's own website could not
   verify"; the record notes which (`site`).
3. The candidate's rejection was a lost answer (`grounding_unavailable`, `url_not_in_grounding`,
   `segment_does_not_state_claim`, `claim_not_in_excerpt`, `validation_failed`, `rejected`), its shape was valid,
   and it came from that stage.

A field is never asked if it is accepted, reported not found, not applicable, refused on its merits
(financial concept, conflict, hiring-fit quality and similar), already re-asked, or a candidate of another
stage (gap-fill answers have already had two asks).

**Asked once.** One request per eligible stage, at most `RESEARCH_REGROUND_MAX_CALLS` per company, chosen by most
unresolved core fields first, at most 10 fields per request so the answer stays short. The attempt is written
to `_reground[stage]` before the request, so a restart never repeats a spent stage (an `in_flight` record, which
never got an answer, may be repeated). Timeouts and failures spend the stage; they are not retried.

**Independent.** The prompt names the fields and one question each and says: search again from scratch, answer
only from a page you open, return null if none states it. The earlier values are not in the prompt, so a
candidate cannot anchor or "confirm" the answer. The known-facts block still lists only accepted facts.

**Separate.**

* The reply is journalled under its own stage name `reground_<stage>`; the original stage reply is untouched.
* It is applied through the ordinary acceptance code, so a value is accepted only if this reply is grounded and
  passes every rule a grounded value passes.
* Accepted: the field is stored as a normal grounded fact and keeps `regrounded` with the first candidate
  (`replaced_candidate`) beside it.
* Not accepted (still ungrounded, not found, refused, request failed): the field is restored exactly as it was,
  the first candidate is unchanged, and the second answer is attached beside it (`reground.second_candidate`,
  `candidate.second_attempts`). Nothing is overwritten and the status stays `found_but_rejected`.
* A candidate is still never a fact: it does not reach typed fields, scoring, qualification or the hand-off.
* A failed re-ground is recorded under `_metrics.reground` and `_reground`, not as a stage failure, so it never
  marks a company as unanswered.

## 3. How the four weak verification cases are handled

The live audit found them in the saved company dumps. Each is now a regression test in
`tests/test_page_verification_strict.py`, with a control showing the same kind of claim still verifies when the
page really states it.

| Case | What was wrong | Rule that now keeps it a candidate |
|---|---|---|
| Pindrop `business_model` = "Subscription" | Confirmed by "*Available with a 3-year subscription ... Terms and conditions apply" | A footnote or legal notice is not a statement about the company; a bare category word must sit in a sentence that frames it as the field (business model, SaaS, sold as ...) |
| Pindrop `target_industries` = ["Insurers"] | The page confirmed 1 of the 3 proposed industries, in a customer-count sentence | A list of generic categories needs at least half of its values stated; each must be in a sentence that names the company and frames it as the field |
| Secureworks `products` | Read from a 10-K with no date, before the Sophos acquisition | A present-tense descriptive claim needs evidence inside its window (365 days; customers and partnerships 730). Undated third-party pages and old documents do not qualify; the company's own standing page, read now, does |
| BeyondTrust `description` | A tagline with a corrupted character, from a news post 542 days old | A value containing a corrupted character is not verifiable; the 365-day window applies |

General rules behind them: generic categories need explicit company context in the same sentence; old
documents cannot establish current facts unless the field is historical by nature (founding year, founders,
funding rounds, investors, subsidiaries, former names are not aged out); the claim must state the field's
meaning, not just contain the words. Authority, freshness and evidence requirements of the existing matchers
are unchanged, and dedicated matchers (leadership, headquarters, funding, headcount ...) are untouched.

**Expected side effect, estimated from the live run's stored dates (not a replay).** Of the 16 page-verified
claims, about 10 would still verify and 6 become candidates: the four above plus Pindrop `growth_signals`
(a press release 591 days old) and FullStory `geographic_presence` (an undated Forbes page). The measured
page-verified count will therefore fall, deliberately.

## 4. Tests

| Suite | Result |
|---|---|
| New: `test_page_verification_strict.py` | 13 passed |
| New: `test_reground.py` | 15 passed |
| Added: dossier tests | 2 passed (11 in the file) |
| Research (all) | **1,443 passed, 37 skipped** (was 1,413 / 37) |
| Server | 127 passed |
| Dashboard unit tests (`npx vitest run --pool=vmForks`) | 58 passed (was 56); `npx tsc -b --noEmit` clean |

The offline suites run with the re-ask disabled by default (an autouse fixture in `tests/conftest.py`, like the
site-first fixture) because the older tests count provider requests; `test_reground.py` turns it on. No existing
assertion was changed or loosened. The updated harness was rehearsed with canned replies (no model spend).

## 5. Remaining risks

1. **Cost and latency.** Each re-ask is another request of about 140 s. Under the defaults a company may use 8
   requests (4 stages, up to 2 re-asks, 2 gap questions); the last live run averaged 5.1. Expect about 7.
2. **Not measured live.** Whether a fresh independent search is grounded more often than the first (the last
   run: 51% of first attempts) is unknown. Long answers lose grounding, hence the 10-field limit; that is a
   hypothesis.
3. **Blocked sites** (BeyondTrust, Cyble return 403 everywhere) still cannot be confirmed from their own pages;
   the re-ask is their only route to a grounded value.
4. **Second candidates are not page-checked.** A second ungrounded answer is kept beside the first but is not
   run through the page confirmation. This is a possible follow-up.
5. **Stricter verification lowers the page-verified count** (section 3) and the category cues are conservative:
   a true statement phrased unusually stays a candidate.
6. **Single sample per company** remains the limit of any one live run.
7. **Phase 5** (web-verified postings into Hiring Need) and **Phase 6** (concurrency) are still deferred; 100
   companies a day is not reachable in sequence at about 12 to 16 minutes per company.

## 6. Proposed second capped live validation (not run; needs your approval)

**Aim.** Measure on the same seven companies whether the independent re-ask recovers fields the first pass
lost, whether the stricter rules remove the weak claims without hurting good ones, and what both cost.

**Scope.** Same seven companies, same order, same harness path as the first live run (site first, four stages,
re-ask, gap questions, page verification, site profiling). One company at a time. No scoring, qualification,
Hunter, Outreach, database write, migration, commit or deploy. Single `GEMINI_API_KEY`, Gemini Enterprise with
Google Search grounding. Local sinks and the durable request ledger as before.

**Request budget (you choose).**

| Option | Per-company ceiling | Total hard cap | Expected use |
|---|---|---|---|
| A (recommended) | 8 (`RESEARCH_REGROUND_MAX_CALLS=2`, default) | 56 | about 45 to 50 |
| B | 7 (`RESEARCH_REGROUND_MAX_CALLS=1`) | 49 | about 40 to 45 |

The previous approval was 42, which is below the new worst case of 8 per company, so a larger cap is needed.
The harness stops at the cap before sending request cap+1 and stops the run. It keeps `APPROVED_CAP = 42` in
code until you approve a number; I will change it only to the number you approve.

**Before running.** Keep the machine awake for the whole run (the first run lost 84 minutes to a host sleep
and one company's gap-fill; use a keep-awake setting or the power plan). Rehearse once with canned replies.

**Measured per company and in total.**

1. Re-ground: eligible stages, requests, fields asked, fields accepted, fields still ungrounded, not found,
   failed; grounded rate of the re-ask replies against the first-attempt rate; requests per recovered field.
2. Coverage on the 35-field and 41-field sets against the Final Test (115 / 117), the first live run (123 / 151)
   and the offline replay (142 / 146).
3. Accepted fields by path: grounded, regrounded, page-verified, own site; candidates left; not returned.
4. Verification quality: every page-verified claim re-audited against its passage; the four known cases must not
   reappear; count of claims the stricter rules turned into candidates.
5. Integrity: first candidates unchanged after the re-ask (checked by comparing candidate values before and
   after), `second_attempts` present, no stage marked failed because of a re-ask.
6. Requests and seconds per company and in total; empty/RECITATION replies; timeouts.

**Success criteria** (so the result is judged against something fixed).

* Safety: requests at or under the cap, no production write, no Hunter call, no refused host.
* Integrity: zero candidates overwritten; zero re-asks on a field that was accepted, not found or already asked.
* Effectiveness: the re-ask produces a grounded accepted value for at least a third of the fields it asks about,
  and BeyondTrust and Cyble each reach at least half of their Final Test accepted count.
* Quality: no weak page-verified claim in the re-audit.
* Efficiency: mean requests per company at or under 7.5 and mean seconds per company at or under 1,000.
* If the effectiveness or efficiency bars are missed, the report will say so and recommend keeping the re-ask
  off by default (`RESEARCH_REGROUND=false`) rather than deploying it.

**Report.** An addition to `final_test_recovery_2026-12-06.md` (or a sibling file), with the request ledger,
per-company tables, the before/after comparison, the audit, remaining defects and a commit/deploy
recommendation. Then stop and wait for your approval.

**Harness changes still needed if you approve** (tooling only): set `APPROVED_CAP` to the approved number,
pass `--per-company`, and extend `live_validation_analyze.py` to print the re-ask tables from the new
`reground` block in `results.json`.
