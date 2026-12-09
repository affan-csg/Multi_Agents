# "Final Test" investigation and recovery (2026-12-06)

Run: `disc-55867fa47ea04746a6482960490bdb17`, job `3e5b4614-524a-4355-8119-f49972aabcd7`, seven Georgia
security companies. Everything below was measured from that run's saved records (GET only). No Gemini
or Hunter request was made, no production row was written, no migration was applied.

## What went wrong

| Measure | Value |
|---|---|
| Gemini enrichment requests | 42 (six per company), 50 minutes of wall time |
| Web searches the model ran | 610, mean 16 per reply. Breadth was not the problem. |
| Replies with text | 38 |
| Replies that carried grounding metadata | 15 (39%) |
| Non-null values in the 23 ungrounded replies | 201, all discarded as "grounding unavailable" |
| Source pages those values cited | 157 cited redirects, already resolved to real pages, then dropped |
| Thinking tokens spent on ungrounded replies | 428k of 640k |
| Empty replies (finish reason RECITATION) | 3 |
| Timeouts | 1 |
| Fields accepted | 115 of 245 tracked |

Other causes found:

* The official-site crawler marked 5 of 7 sites "challenged". The rule fired on the words "captcha" or
  "access denied" anywhere in a normal page, and it stopped at the first blocked address instead of
  trying the `www` host. Pindrop's `www` site was readable. Cyble and BeyondTrust are blocked on every host.
* Secureworks now redirects to sophos.com. The crawler reported "unreachable" and recorded nothing.
* Products, customers, partnerships, news, initiatives and stated challenges were never asked for.
* The dossier dropped every verified executive (it read a key the stored evidence does not use), the
  Funding and Revenue chips ignored accepted depth values, operating locations never rendered, and
  source counts never rendered.
* Not a research defect: the run set `auto_qualify_top` to 0 and Hunter did not run, so there are no pain
  summaries, angles or contacts, and every company is `unverified_pipeline` by design.

## What changed

| Area | Change | Files |
|---|---|---|
| Measurement | Offline replay of a job's saved replies through the same code a live run uses. It reproduced the stored database results exactly (115 accepted both ways). | `scripts/replay_saved_replies.py`, `research._interpret_response` |
| Candidates | A rejected value is kept on its field with its source page, quoted text and reason. It never reaches typed fields, scoring, qualification or the Outreach hand-off. | `csg/recovery.py` |
| Page verification | A candidate is fetched from the page it cites, then from the company's own pages. It is accepted only if the existing matchers confirm it under the existing authority and freshness rules, and then through the ordinary acceptance code. Labelled `page_verified`. | `csg/recovery.py`, `page_confirmation._check` |
| Retries | The blind full retry is off by default (`RESEARCH_EMPTY_GROUNDING_RETRIES`). One extra gap question covers only lost fields, never fields reported absent. | `research.py` |
| Prompts | Each stage lists only its own keys. Excerpts are capped at 25 words. | `research._core_schema` |
| Crawler | Challenge rule needs a near-empty page. The `www` host is tried after a blocked bare domain. Fallback pages are read when only the home page is walled. Off-domain redirects are recorded as an identity signal. New page kinds: legal, partners, news, investors. 20 pages, 60 s. | `site_profile.py` |
| Site first | The site is read before the model is asked, its summary aims the prompts, its pages confirm candidates, and the later profiling pass reuses the same crawl. | `research._read_own_site` |
| Site facts | A first-party site fact may fill a field whose model claim was only ungrounded. A claim refused on its merits stays refused. | `site_profile._apply_facts` |
| Market stage | Products, named customers, partnerships, recent news, initiatives, stated challenges. | `research_fields.py`, `research.py` |
| Dashboard | Verified, verified on the source page, verified on the company's own site, found-but-unverified (value shown, labelled, excluded), provider failure and not found are separate. Leadership, funding, revenue, locations and source counts fixed. | `dossier.py`, `Dashboard/src/...` |

## Measured on the same 42 saved replies

The replay counts 287 fields per run: the original 245 plus six market fields per company. Same replies,
no new model call.

| | Before | After |
|---|---|---|
| Accepted fields | 117 | 146 |
| By evidence path | grounded 115, own site 2 | grounded 115, read on the cited page 21, own site 10 |
| Rejected values kept visible as candidates | 0 | 40 |
| Pindrop | 0 | 12 |
| Apptega | 8 | 15 |
| OneTrust | 13 | 20 |
| FullStory | 22 | 25 |
| BeyondTrust, Cyble, Secureworks | 20, 27, 27 | 20, 27, 27 |

The 21 page-verified claims were read one by one against the passage each was confirmed from. All but one
state what the value says. The one that did not (a short category such as "Software" confirmed by a
heading that does not name the company) led to a tighter rule, now tested. A free-text value confirmed
word for word proves the words are on the cited page, not that they answer the field's question; the same
limit applies to a grounded claim.

The replay cannot show the effect of the market stage, the shorter prompts or the lost-field gap question,
because those change what the model is asked. Those need an approved live test.

## Remaining defects

* 22 fields are `not_returned` because three replies came back empty (RECITATION). Only a live re-ask
  can recover them. The shorter excerpts are a hypothesis for fewer of these, not a measured fix.
* Cyble and BeyondTrust block bots on every host. Their facts stay as grounded or as candidates.
* Candidates the cited page only paraphrases stay candidates (the matchers confirm word for word).
* Gemini often cites aggregator pages that return 403 or are low authority. The company's own pages
  rescued some of these, not all.
* Hiring signals from roles the model finds are still not used for Hiring Need (Phase 5, deferred).

## Not done, by decision

Phase 5 (web-verified postings into Hiring Need) and Phase 6 (concurrency) are deferred. No scoring
formula, qualification criterion, migration, Outreach code or production record was changed.

## Verification

| Suite | Result |
|---|---|
| Research | 1,413 passed, 37 skipped (was 1,368 passed, 37 skipped) |
| Server | 127 passed |
| Dashboard unit tests | 56 passed (was 49). Run with `--pool=vmForks`: the default pool crashes on every file on this machine, including an empty test. |
| Dashboard type check | clean |

Existing tests that encoded the three-stage layout, the single gap call or the "not available" label were
updated for the new design. None was weakened: each now asserts the same property against the new
constants.

## Operating notes

* New switches, all on by default: `RESEARCH_SITE_FIRST`, `RESEARCH_PAGE_RECOVERY`. Off by default:
  `RESEARCH_EMPTY_GROUNDING_RETRIES` (set to 1 to restore the blind retry).
* The request version is now `2026-12-site-first-recovery-v5`. Older stored companies are not re-researched
  automatically; the re-research planner will list them as outdated, and it is capped and opt-in.
* A live run now makes up to four stage calls and two gap calls per company. The second gap call is asked
  only when fields were lost, so a typical company makes five.
* Run `python scripts/replay_saved_replies.py --job <job_id> --recover --out data/replay/<name>.json`
  to measure any saved cloud job. It reads production with GET only and writes nothing.

---

# Capped live validation (2026-12-06)

The same seven companies were researched live with the Phase 1-4 code. Raw data: `data/live_validation/`
(git-ignored): `live/results.json`, `live_cyble_rerun/results.json`, the saved replies and events per company,
both request ledgers and the full company dumps. Tables below come from `scripts/live_validation_analyze.py`.

## 1. Test scope and request ledger

| Item | Value |
|---|---|
| Companies | OneTrust, BeyondTrust, Pindrop, Secureworks, Apptega, Cyble, FullStory (Final Test order, one at a time) |
| Code path | `enrich_company_firmographics` (site first, four stages, gap question, page verification), then the site-profiling pass. Request version `2026-12-site-first-recovery-v5` |
| Per-request limits | 180 s plus 45 s late-reply grace, as in the worker |
| Not run | scoring, qualification, contacts, Hunter, Outreach hand-off, page-confirmation annotation, job discovery |
| Approved cap | 42 Gemini requests |
| Requests made | **41**: 36 in the main run, 5 in a Cyble re-measurement (see below). 0 refused |
| Host | all 41 to `aiplatform.googleapis.com` (Gemini Enterprise, single `GEMINI_API_KEY`, Google Search grounding) |
| Per company | 5 each; Pindrop 6 (a second lost-field gap question) |
| Production safety | Supabase, Hunter, Groq, Tavily, Anthropic and extra Gemini variables blanked before import; HTTP layer refuses those hosts; the shared Gemini scheduler row, diagnostic events and `api_usage` were replaced by local sinks; no database connection was opened. The only event text mentioning Supabase is the `queue_backend` label on the stubbed admission event |
| Rehearsal | a no-spend rehearsal with canned replies proved the cap stops the run exactly at the limit |

**The Cyble re-measurement.** The host machine went to sleep from 15:34:42Z to 16:58:22Z (Windows power log),
in the middle of Cyble's gap-fill request. The request timeout is clock-based, so that one request "took"
5,240 s and was then cancelled; the first Cyble sample is therefore missing its gap-fill stage. This is a
test-machine artifact, not a pipeline defect. Because 6 requests of the cap were unused, Cyble alone was
researched again under a separate ledger capped at 6 (5 used). Both samples are reported. Totals are shown
with the first sample and with the re-measurement substituted, so neither is hidden.

## 2. The 115 versus 117 discrepancy, reconciled

* 115 = accepted fields on the **original 35 tracked fields** per company (245 in total), both in the database and
  in the first offline replay.
* 117 = accepted fields on the **expanded 41-field set** (287 in total). The extra two are OneTrust's `products`
  and `customers`, which the Final Test's own-site crawl accepted; they were not counted in the 35-field set.
* Every number below is therefore given twice: like for like on the 35 fields (denominator 245), and on the 41
  (denominator 287).

## 3. Before and after

Accepted fields.

| Company | Final Test (35) | Offline replay (35) | **Live (35)** | Final Test (41) | Offline replay (41) | **Live (41)** |
|---|---|---|---|---|---|---|
| OneTrust | 11 | 19 | 13 | 13 | 20 | 18 |
| BeyondTrust | 20 | 20 | 6 | 20 | 20 | 11 |
| Pindrop | 0 | 11 | 19 | 0 | 12 | 21 |
| Secureworks | 27 | 27 | 31 | 27 | 27 | 32 |
| Apptega | 8 | 14 | 26 | 8 | 15 | 31 |
| Cyble | 27 | 27 | 6 (re-measured 9) | 27 | 27 | 10 (re-measured 15) |
| FullStory | 22 | 24 | 22 | 22 | 25 | 28 |
| **Total** | **115 (46.9%)** | 142 (58.0%) | **123 (50.2%)**; Cyble re-measured 126 (51.4%) | **117 (40.8%)** | 146 (50.9%) | **151 (52.6%)**; Cyble re-measured 156 (54.4%) |

Like for like (35 fields) the live gain is **+8 fields (+3 points)**, much smaller than the offline replay
predicted (+27). On the expanded 41-field set the gain is +34 (+12 points), but most of that is the new market
fields, which the Final Test never asked for. The result is uneven:

* Gains: Pindrop 0 to 19, Apptega 8 to 26, Secureworks +4, OneTrust +2.
* Losses: BeyondTrust 20 to 6 and Cyble 27 to 6 (9 re-measured). In the Final Test every Cyble reply was grounded
  and BeyondTrust's retried gap-fill grounded; this time several replies came back without grounding and
  neither site can be read by us (403 on every host), so the values stayed candidates (BeyondTrust 22,
  Cyble 21 and 18).
* Each company was sampled once (Cyble twice: 10 and 15 accepted against 27 in the Final Test). Grounding is
  provider-side and varies run to run, so single-sample differences of this size are not reliable.

Where the 151 accepted fields came from (first sample, 41-field set): **grounded 132, verified on the cited page 16,
verified on the company's own site 3.** Fields found but still unverified are kept as labelled candidates: 88
(85 with the Cyble re-measurement). No field was `not_returned` (the Final Test had 24).

## 4. First-attempt grounding and recovery

| Measure | Final Test | Live |
|---|---|---|
| Replies with text | 38 | 35 (36 with the Cyble re-measurement) |
| Replies carrying grounding metadata | 15 (39%) | 18 (51%; 50%) |
| First attempts only (live has no blind retry) | 12 of 26 (46%) | 18 of 35 (51%) |
| Empty / RECITATION replies | 3 | **0** |
| Timeouts | 1 | 1 (the host-sleep artifact above) |
| Stage grounded, live | | identity 5/7, financials 5/7, profile 2/7, market 5/7, gap-fill 1/7 |

* Grounding did not meaningfully improve (46% to 51% on first attempts, n is small). The shorter prompts did
  coincide with no RECITATION failures (3 to 0), which is encouraging but not proof.
* The long answers (profile, gap-fill) are the ones that lose grounding.
* Recovery of values from ungrounded replies: 164 claims were checked against pages (121 pages read, 169 s in
  total); **16 were confirmed on the cited page and 3 on the company's own pages, 85 to 88 stayed unverified
  candidates: about 15% recovered** (the offline replay recovered about 15% as well). Candidates were never
  counted as facts.
* Audit of the 16 page-verified claims against the passage each was confirmed from: 12 clearly supported;
  4 weak: Pindrop `business_model` ("Subscription", from a warranty footnote), Pindrop `target_industries`
  (only "Insurers" of a wider sentence), Secureworks `products` (confirmed from a February 2024 10-K, before the
  Sophos acquisition) and BeyondTrust `description` (a tagline whose trademark symbol was stored as a broken
  character). Four of the 16 also carry a later `page_check` of "inconclusive" on their evidence record.
* The queue's late-reply grace saved 3 of 4 late replies.

## 5. Market stage

| Field | Accepted (of 7) | Candidate | Not found |
|---|---|---|---|
| products | 7 | 0 | 0 |
| customers | 5 (6) | 1 | 1 (0) |
| partnerships | 5 | 2 | 0 |
| recent news | 5 | 2 | 0 |
| initiatives | 4 | 1 | 2 |
| stated challenges | 2 (3) | 2 | 3 (2) |

Figures in brackets are with the Cyble re-measurement. In total 28 of 42 market fields were accepted (30 with
the re-measurement), against 2 market-type fields in the whole Final Test. The market reply itself was grounded
for 5 of 7 companies (not for Pindrop and Secureworks).
Quality read from the stored values: products, named customers (each backed by a case study or customer page),
partnerships and dated news are company-specific (for example BeyondTrust's December 2026 Ingram Micro
agreement, Fullstory's November 2026 StoryAI release, Apptega's July 2026 CFO appointment). Initiatives and
stated challenges are the weakest: some come from engineering blog posts (Fullstory's "Independent Deploys")
or are generic ("fast market shifts" for OneTrust).

## 6. Latency and request efficiency

| | Final Test | Live |
|---|---|---|
| Requests per company | 6.0 (42 total) | 5.1 (36 total; 41 with the re-measurement) |
| Mean seconds per company | 773 | 706 (6 companies, Cyble's sleep sample excluded); 693 with the re-measurement |
| Mean seconds per request | about 129 | about 139 |
| Mean seconds per stage | | identity 117, financials 131, profile 147, market 143, gap-fill 118 |
| Site crawl before the first model call | none | about 30 to 40 s, no model cost |

Fewer requests, because the blind retry is gone and a fifth stage was added, but each request is not faster.
At about 11.5 minutes per company in sequence, 100 companies a day is roughly 19 hours; that needs concurrency
(Phase 6, deferred) and has not been tested.

## 7. Crawler and site-first results, confirmed live

* Three sites that the Final Test marked "challenged" were read normally: Pindrop (the `www` host), Apptega
  and FullStory (19 to 21 pages each, including leadership, legal, customers, partners and news pages).
* Secureworks was recorded as `redirected_off_domain` to `sophos.com` instead of "unreachable".
* BeyondTrust and Cyble return 403 on every host and every fallback page, as before.
* Own-site pages confirmed leadership for OneTrust, Pindrop and FullStory, and founders for OneTrust.

## 8. Remaining defects and risks

1. **Candidates are never re-asked.** The lost-field gap question covers fields with no value. A field the
   model found but could not ground (a candidate) gets no second chance, and on a blocked site (BeyondTrust,
   Cyble) nothing else can confirm it. In the Final Test the blind retry recovered 5 of 14. This is the main
   cause of the BeyondTrust and Cyble losses. The second gap question fired once (Pindrop) and was itself
   ungrounded.
2. **Grounding is a lottery.** Roughly half the replies are ungrounded whatever the prompt, and page
   verification recovers only about 15% of what they carry.
3. **Four weak page-verified acceptances** (section 4). The recovery's word-for-word match accepts short
   categories and old documents more readily than a reviewer would.
4. **Initiatives and challenges** are low-value as collected.
5. **Single sample per company.** Differences of the size seen for Cyble and BeyondTrust are within the
   run-to-run variance; this test measures plumbing and rough effect, not a stable rate.
6. **Throughput** is unchanged in kind: about 140 s per request.
7. **Not measured:** page-confirmation annotation, scoring, qualification, hand-off, and any run of 100 companies.
8. Harness note: the host sleep stretched one request; the worker's clock-based timeout would behave the same
   on a sleeping machine but not on Cloud Run.

## 9. Recommendation

* **Commit: yes.** The changes are additive, the evidence rules are unchanged, candidates stay out of scoring
  and hand-off, the full offline suites pass (Research 1,413, Server 127, Dashboard 56), and the live run
  confirmed the crawler fixes, the off-domain record, the market stage, the page-verified path and the zero
  RECITATION result. Nothing was written to production.
* **Deploy: not yet.** The live result does not show a reliable coverage gain on the original fields (+3 points
  on one sample, with two companies worse than before), and removing the blind retry hurt blocked sites.
  Before deploying, decide:
  (a) one targeted re-ground request for stages whose reply was ungrounded and whose site could not confirm the
  candidates (cost: up to one request per such stage, still within about 6 per company);
  (b) tightening the short-category and stale-document acceptances found in the audit;
  (c) the concurrency plan needed for 100 companies a day.
  A second capped live test on the same seven companies would then be needed to measure (a) and (b).

## Verification of this validation

Tooling only was added: `scripts/live_validation_final_test.py` (the capped harness) and
`scripts/live_validation_analyze.py` (the tables). No file under `src/` or `tests/`, the Dashboard or the
Outreach Agent was changed during the validation. Nothing was committed, pushed or deployed.
