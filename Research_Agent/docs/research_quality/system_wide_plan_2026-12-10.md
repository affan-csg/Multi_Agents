# Research Agent: system-wide quality plan (2026-12-10)

Goal: complete, accurate, current research for any company, from the same single Gemini key
with Google Search grounding. Quality comes before runtime and cost.

## Rules that hold for every phase

- No live Gemini calls, database writes, migrations, commits, pushes or deploys without approval.
- Scoring formulas, qualification criteria and Outreach are not touched. Values that scoring reads
  (`funding`, `revenue`, `industry`, `description`, headcount, `hiring_signal`) are never rewritten by a
  new "which is newer" rule; newer information is stored and shown beside them.
- No rule names a company. Every fix is expressed in terms of titles, dates, URLs, page types or
  field semantics, and is tested on invented companies from several industries.
- No unsupported claim is accepted. New acceptance paths require a page that states the claim.

## What the evidence shows

Sources: the 2026-12-09 audit, Phases 1-3, and the 2026-12-10 live test (6 companies, 255 claims
checked against their cited pages).

| # | Defect | Evidence |
|---|---|---|
| D1 | A follow-up finding with a source link over 300 characters is discarded | 10 of 39 findings lost |
| D2 | A title abbreviated inside a longer title does not match its spelled-out form | "Co-CEO" rejected against "Co-Chief Executive Officer" |
| D3 | Links the model wrote wrongly are stored as sources | 5 claims with dead links |
| D4 | A person held as unconfirmed can only be confirmed by the company's site, which may be blocked | co-CEOs, security chief, product chief hidden |
| D5 | A future start date is ignored | incoming CFO shown as current |
| D6 | Old sources supply present-tense facts | 2018 announcement used for current products and customers |
| D7 | Hiring text comes from third-party trackers that disagree with the job board | 270 vs 161; 21 vs 2; 146 vs 49 |
| D8 | Department names listed as open roles; job-ad duty lines accepted as staffing fit | Vanta, Warby Parker |
| D9 | A database's share-class label shown as the latest funding round | "Series Junior" |
| D10 | A stage that times out is not asked again in the same run | 6 identity fields lost |
| D11 | Fields filled in the earlier run were lost | industry, initiatives, challenges, customers |
| D12 | The follow-up asks about too few roles and shares one request with everything else | no security, product, marketing or legal role asked |

## Phases

Each phase ends with its own tests and a replay of all saved replies.

**Phase A: measurement.** One replay harness over every saved reply (three runs, 14 companies),
running the same code a live run uses, with page fetches recorded once so before and after read
identical inputs. Metrics: fields filled, leaders shown and held back, findings kept, sources that are
openable, contradictions recorded, and a checklist of facts verified by hand (grading only, kept out of git).

**Phase B: nothing found is lost.** D1, D3, D10. URLs are never cut or rewritten; a broken link is
repaired from Google's grounding list or dropped from the source slot; a failed stage gets one more
attempt; round-trip tests through persistence, resume and re-research.

**Phase C: evidence matching.** D2, D11. Title and name comparison that understands abbreviations,
joined titles, nicknames and punctuation; a review of every rejection reason across all saved replies and
a fix for each one that rejects a stated fact.

**Phase D: people.** D4, D5, D12. A held name is confirmed by the page it cites or by a second
independent source; incoming and departed officers are labelled; duplicates merged.

**Phase E: accuracy and recency.** D6, D8, D9. Source age, cross-field contradictions (headcount,
headquarters, ownership, funding), and meaning checks for hiring fit, open roles and round names.

**Phase F: hiring and job boards.** D7. The company's job board is the authority for openings; third-party
figures are labelled and never override it.

**Phase G: website and blocked sites.** Page selection and extraction checked on a varied set of real
sites over HTTP; fallbacks that stay within what a site allows (no bot-protection bypass).

**Phase H: search and follow-up research.** D12. Wider decision-maker list, a separate follow-up for
people and for business facts, source and date instructions that address the observed failures.

**Phase I: final validation.** Full test suites, before/after report, remaining limitations, and a
proposed live test (the only way to measure the prompt changes in Phase H).

## Reference projects: what is taken from them

| Idea | From | Phase |
|---|---|---|
| Dated claims, newest wins, departed people removed | Sellbird | D, E |
| Corroboration by independent domains, enforced in code | AI-Deep-Researcher | D |
| "What is still unanswered" follow-up | Local Deep Research, AI-Deep-Researcher | H |
| Reject block and junk pages; one fetch per URL | GPT Researcher | A, G |
| Label whether a fact was found, fetched or verified | Browser Use | D, E |

Not taken: a headless browser, other search APIs or models, open-ended research loops.

## How success is measured

- Every defect D1-D12 has a test that fails on the old code and passes on the new.
- Replay: no field that was correctly filled before is lost; every hand-verified fact is no worse.
- Live behaviour of new prompts and extra calls is reported as untested until a live run is approved.

## Results (2026-12-10, offline)

All nine phases are implemented locally. Nothing is committed or deployed, and no Gemini call was made.

### What changed, by root cause

| # | Fix | Where |
|---|---|---|
| D1 | Source links are never cut anywhere | `recency.py`, `recovery.py`, `discovery/grounding_trace.py` |
| D2 | Titles and names compared by meaning: abbreviations, joined titles, nicknames | `titles.py` |
| D3 | A garbled redirect link is repaired from Google's list, or removed so the value is only a candidate | `discovery/research.py` |
| D4 | A held-back leader is shown when its cited page states it, or two publishers (one authoritative) do; not if the company's leadership page omits an executive appointed over six months ago | `recovery.py` |
| D5 | A future start date marks the person incoming; they displace nobody | `recency.py`, `dossier.py` |
| D6 | A present-tense fact from an old dated article is shown "as of" that date | `consistency.py` |
| D7 | Job-board openings and titles are shown over third-party hiring text | `consistency.py`, `job_intelligence.py` |
| D8 | Team names are labelled as such; job-advert duty lines are not a staffing signal | `consistency.py`, `claim_quality.py` |
| D9 | A database share-class label is not shown as a funding round | `consistency.py` |
| D10 | A timed-out, dropped or unparsable stage is asked once more; request timeout 180 s to 300 s | `discovery/research.py`, `discover.py` |
| D11 | Wrong rejections fixed: growth stated in figures, two separate hiring statements, openings counted by function, researched industry discarded beside a discovery guess | `discovery/research.py`, `claim_quality.py`, `recovery.py` |
| D12 | People have their own follow-up request with three more roles; per-stage search advice; the four-search cap on challenges is removed | `coverage.py` |
| also | Website analytics tags are no longer recorded as the company's technology stack | `discovery/site_profile.py` |
| also | Two differing headcounts are shown as a disagreement | `consistency.py` |

Values that scoring reads are not rewritten by any of these.

### Replay of every saved reply (20 company runs, 14 companies, identical recorded web pages)

| Measure | Before | After |
|---|---|---|
| Fields filled (of 820) | 650 | 652 |
| Leaders shown | 112 | 114 |
| Follow-up findings kept | 29 | 39 |
| Sources that cannot be opened | 7 | 0 |
| Job boards found | 12 | 12 |
| Hand-checked facts correct (of 40) | 26 | 38 |

Three fields are no longer filled, all deliberately: two cited a link that does not exist (still kept
and shown as candidates), and one was a job-advert line recorded as a staffing signal.

The facts were mostly chosen from the defects found in live testing, so the 26 to 38 gain measures
that those are fixed, not accuracy in general.

### Limitations that remain

- Many sites refuse automated readers (Drata, Warby Parker, Spring Health, Cyble, Pindrop, BeyondTrust,
  Vanta's apex). Pages that refuse are not worked around, so facts there rest on third parties.
- Gemini does not find everything: Optro's current CFO, Warby Parker's general counsel.
- Two leaders Gemini did find stay held back: one cites a blocked page, one a publisher that is not authoritative.
- Some wrong values pass every rule, for example a headquarters taken from an out-of-date directory.
- The prompt changes and the second follow-up cannot be measured by replay. They need a live run.
- Each company now costs six requests instead of five, plus any retry.
- `tests/test_benchmark_harness.py` has a pre-existing 1 ms timing flake.

### How to measure again

    python scripts/replay_all.py --out data/replay/system/after.json
    python scripts/replay_all.py --compare data/replay/system/before.json data/replay/system/after.json

## Readiness audit before the live test (2026-12-10)

Five problems found and fixed. None changes scoring, qualification, Outreach or the database.

| Problem | Evidence from saved replies | Fix |
|---|---|---|
| Prompt asked for one sentence per field, so lists stopped at one item | `recent_news` never over 2 items, `initiatives`/`stated_challenges` never over 1 (70 replies) | One sentence per item; list fields named and asked for in full |
| List items cut at 160 characters | challenges and initiatives ended mid-sentence | 400 characters |
| Follow-up asked only a fixed list, capped at 8 | 112 of 146 unfilled fields never re-asked | Never-answered fields first, then the rest, up to 16. `industry` excluded (scoring reads it) |
| Follow-ups were not retried; empty answers were not retried | code | Same single retry as the stages |
| Live-test runner not ready | 6 requests per company; one refusal stopped the run; no job boards; sequential | 64 total, 8 per company, 2 at a time, job-board step |

Verification: 1960 Research tests passed (61 skipped), 137 Server tests passed (11 skipped), replay of all saved replies unchanged (652 fields, 38/40 facts), 8-company rehearsal made 48 canned requests with none refused. The effect of the prompt changes is only measurable with live calls.

Live test command (needs approval), from `Research_Agent/`:

    python scripts/live_validation_final_test.py --live --approved --inputs data/live_validation/inputs_readiness.json --tag _readiness
