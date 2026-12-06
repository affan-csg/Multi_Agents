# Consolidated research-quality pass

Date: 2026-12-06. Uncommitted and undeployed. No Gemini or Hunter call, no
production read or write, no migration, no Outreach change. Scoring formulas,
gate thresholds (coverage 0.75, supported share 0.40) and qualification criteria
are unchanged; where a rule had to be decided it is listed under "Needs your
decision" and nothing was decided silently.

Evidence for everything below is the saved five-company run
(`data/live_test/original_run_2026-12-05`, `data/live_test/live`) including the
four raw Abnormal replies that run saved, plus synthetic fixtures. Nothing here
shows a live improvement; see "What is not known".

## 1. What the saved run says

The Abnormal-only rerun (2026-12-06 00:42-00:54, 4 requests, 31 of 35 used) had
already happened when this pass began; the earlier note called it "not run".

| Measured (19 stages that ran, 5 companies) | Value |
|---|---|
| Requests | 31 (27 in stage metrics plus Abnormal's first 4), 6.2 per company |
| Stage answered with usable grounding on the first request | 11 of 19 (58%) |
| Stages that needed the retry | 8 (42%); 3 recovered, 5 ended ungrounded |
| Stage duration | median 178 s, mean 178 s, max 326 s |
| Company wall time | 713-797 s (about 12.4 min), companies run one after another |
| Page confirmation | 6-18 s per company |
| Tokens per reply (Abnormal, 4 replies) | 18-29k total; 11-21k of it is the model thinking before it answers |

### Why replies had no sources (Gemini grounding)

The four Abnormal replies are the first raw replies kept. What they show:

| Reply | Searches | Chunks | Supports | Answer chars | Thinking tokens |
|---|---|---|---|---|---|
| financials | 12 | 6 | 9 | 8,588 | 20,620 |
| profile, attempt 1 | 20 | **0** | **0** | 14,385 | 15,400 |
| profile, attempt 2 | 10 | **0** | **0** | 15,235 | 19,499 |
| gap fill | 19 | 7 | 7 | 7,651 | 11,263 |

- Both ungrounded replies ran searches, finished normally (`STOP`), carried
  source URLs in the answer text, and returned no grounding chunks or supports.
  The provider did the work and did not attach it.
- They are the two **longest** answers (14-15k characters, 5.5-6.1k answer
  tokens, against 7.6-8.6k and 3.5-3.8k for the replies that grounded). The
  profile stage asks for 12 fields, six of them lists, each repeated as a value
  and as an `_excerpt` the code then discards in favour of the provider's own
  segment.
- Search count does not separate them (20 and 10 searches failed; 12 and 19
  succeeded). Malformed queries ("OR OR", a bare "OR") appear in some replies.
- The retry resends the identical prompt at temperature 0.1, so it is close to
  the same request; it recovered 3 of 8.
- **Not established:** that length causes it. The sample is four replies, and
  Starburst's identity stage, a small one, also failed twice. The code now
  records tokens and empty-query counts per reply so a controlled test can say.

**No change was made to the grounding rules or the default prompt.** What was
added is off unless asked for (section 3).

### Root causes shared by several defects

1. **Identity is learned too late.** Abnormal's domain redirects to
   `abnormal.ai`. The alias was found only by page confirmation and job
   discovery, after every source had been graded. So the official site crawl
   failed (`host_outside_domain: abnormal.ai`, nothing read), `abnormal.ai`
   pages were stored as tier 4 "unclassified", and the company's own team page
   was graded like a stranger's.
2. **A band was parsed as a number.** `"500 to 999 employees"` read as
   `(500, 500)` because the range test required no space before "to"; the same
   for `"1,001 - 5,000"`. The band was then flagged against a separately stored
   500 and the field graded **contradicted**. The band was also never saved:
   the code recorded it before the outcome existed.
3. **The one gap call chose low-value fields.** After the profile stage came
   back ungrounded, the gap call asked for `founded_year` and `business_model`
   while `description`, `services` and `hiring_service_fit` (core coverage)
   stayed empty.
4. **A quotation could be the model's own words.** Stored "excerpts" are the
   provider's grounding sentence; the Dashboard showed them under "Excerpt".

## 2. Changes

| Area | Change | Where |
|---|---|---|
| Identity | home page read once before research; a redirect that names the same company is stored as `_identity` | `aliases.py`, `discovery/research.py` |
| Identity | site crawl follows a proven alias; source tier and page checks use it, including for items stored before the proof | `discovery/site_profile.py`, `evidence_strength.py`, `page_confirmation.py` |
| Headcount | a band is read as a band; stored as the lower bound (scoring still reads one integer) plus `range`; no exact claim is invented beside it; overlapping statements are not a conflict; old flagged conflicts are re-judged | `headcount.py`, `models.py`, `reconciliation.py`, `evidence_strength.py` |
| Source authority | publisher *kind* (company, wire, filing, newsroom, database) separate from tier; trade press added; sponsored paths stay tier 4 | `source_authority.py` |
| Evidence policy | one trustworthy source of a kind that can settle the claim is enough (section 4) | `evidence_strength.py` |
| References | every accepted fact lists publisher, kind, URL, a page passage only if a page was read, the provider's statement labelled as such, dates and reason | `references.py`, `dossier.py`, Dashboard |
| Gap call | asks for core profile facts an ungrounded profile stage lost, before optional depth fields; still one call | `discovery/research.py` |
| Saved replies | thought signatures and search-widget HTML dropped: 344,718 to 65,265 bytes (-81%) on the four saved replies; replay and grounding shape identical | `discovery/reply_journal.py` |
| Diagnostics | per reply: thinking, answer and prompt tokens, empty-query count | `discovery/research.py` |
| Exports | Excel: held companies' contacts leave the main sheet for a labelled review sheet, plus a Contact Status column; PDF marks held contacts; bands shown as bands in CSV, Excel, PDF, Dashboard | `export_excel.py`, `export_pdf.py`, `export.py` |
| Capacity | `RESEARCH_ENRICH_CONCURRENCY` (default 2, unchanged) | `discover.py` |

CSV and JSONL already withheld held contacts; unchanged.

## 3. Switches for a future approved live test (both off)

Neither is a fix: neither can be shown to help without live requests.

- `RESEARCH_GEMINI_THINKING_LEVEL=low|medium|high` sets the request's thinking
  level. 11-21k of each reply's tokens are thinking, most of a call's 150 s.
- `RESEARCH_COMPACT_ANSWERS=true` tells the model to omit `_excerpt` keys and
  the evidence arrays. Validated claims already take their text from the
  provider's segments, so those copies are discarded; the test
  `test_a_compact_answer_without_excerpts_is_validated_exactly_as_before`
  shows acceptance is unchanged when they are absent.

## 4. Evidence policy as implemented

| Policy class | Stored class | Meaning |
|---|---|---|
| A. one trustworthy source | `page_confirmed`, `grounded_authoritative` | cited page read and states it; or a source of a kind that settles this claim, whose grounding statement states it, not refuted, not stale |
| B. corroborated | `corroborated`, `page_confirmed_corroborated` | two independent publishers (unchanged, no longer required) |
| C. partial | `partly_unsupported`, `historical_only` | some values unstated; or only too-old evidence |
| D. weak | `weak`, `unsupported`, `contested`, `navigation_text`, `not_meaningful` | not promoted |
| E. contradicted | `contradicted` | a source disagrees; both kept |

What settles a claim alone:

| Source kind | Alone is enough for |
|---|---|
| the company's own pages (including a proven rebrand), wires, regulatory filings | any claim |
| a newsroom that reports and corrects | funding, valuation, investors, revenue, ARR, headcount, ownership, founders, leadership, growth and hiring trends |
| a database or review site (LinkedIn, Crunchbase, G2, Owler, ZoomInfo, Glassdoor, Built In, Wikipedia) | nothing; still counts toward corroboration |

Rules kept: the statement must be the provider's grounding segment for that
source (evidence now carries `grounded_statement`) or the page itself, never the
model's assertion; a source that was read and did not state the claim withdraws
its unread siblings; stale evidence does not support a present claim.
`evidence_type` is untouched because the research assessment reads it
("direct" makes an assessment row "verified"), and assessment readiness is not
being changed here.

Example, from the tests: a funding claim `$250M Series D` whose statement the
provider attributes to securityweek.com is supported alone. The same publisher
cannot settle "what the company sells". A Crunchbase page cannot settle either.

### References as shown

```
funding    $250M Series D                       supported
  securityweek.com  [news publisher, tier 3]  https://www.securityweek.com/...
  Search provider's statement (not a quotation, page not read): $250M Series D
leadership Evan Reiser, Founder & CEO            supported
  abnormal.ai       [the company's own site, tier 1]  https://abnormal.ai/about/team
  "Evan Reiser, Founder & CEO"     (text read from the page; published 2026-11-01)
```

A quotation appears only when a page read produced it. For the saved Abnormal
funding claim the page returned HTTP 403, so no quotation is shown.

## 5. Measured on saved data (no model call)

Regrade of the five saved companies with the new code (their records predate
the new flags, so this is a floor):

| Company | Stored supported share | New code on stored data | Changed fields (mine) |
|---|---|---|---|
| Abnormal | 20% | 20% | employee_range: contradicted -> historical_only |
| Anyscale | 59% | 59% | growth_signals: weak -> grounded_authoritative |
| Starburst | 44% | 33% | none (this drop is the earlier customers rule, not this pass) |
| Vanta | 24% | 28% | founders: weak -> grounded_authoritative |
| W&B | 31% | 28% | none (earlier hiring-fit rule) |

Simulating a re-research (marking the stored Gemini items `grounded_statement`)
adds `company_classification` to Abnormal (25%), `description` to Anyscale (62%)
and `employee_range` to W&B (31%). Passing companies: still 1 of 5. **The
evidence policy does not turn a failing company into a passing one on this
data;** the failures are mostly missing or third-party-only evidence.

Abnormal's site, replayed from the pages the live run cached: before, the crawl
read nothing (`unreachable`); now it reads `abnormal.ai` and accepts
`official_website` and `description` from the company's own page (the team page
was not in the cache, so leadership and services could not be replayed).

## 6. Needs your decision

- **Aggregator tiers.** zoominfo, owler, g2, capterra, glassdoor, builtin stay
  tier 3 so corroboration counts do not move. They can no longer settle a claim
  alone. Moving them to tier 4 is the other option.
- **Hiring fit from postings.** `hiring_service_fit` could be filled from an
  employer's own verified postings (real titles, real URLs, no model). It would
  raise core coverage and let more companies pass the gate, so it is a gate
  decision and was not made.
- **`ENRICH_CONCURRENCY`.** See section 7.
- **Assessment `evidence_type`.** Grounded single-fact claims are still
  "inferred" in the research assessment, so assessment readiness is unchanged.

## 7. Capacity (measured, not claimed)

From the saved run: 6.2 requests and 12.4 minutes per company with companies
researched one at a time; the shipped worker runs two at once.

| Concurrency | 100 companies, wall time | Requests | Tokens (24.5k per request) |
|---|---|---|---|
| 1 | about 20.7 h | ~620 | ~15M |
| 2 (current) | about 10.3 h | ~620 | ~15M |
| 5 | about 4.1 h | ~620 | ~15M |

This is arithmetic from one five-company sample, not a capacity result.
Unknown, and decisive: whether grounding holds with five companies searching at
once (an earlier benchmark saw ungrounded replies rise under a burst of stages);
the key's daily request and token quota; and whether the 42% retry rate holds.
Quality cost to remember: 5 of 19 stages ended without usable sources.

## 8. What is not known

- Why the provider omits sources. Four raw replies, one pattern (the two longest
  answers), no controlled comparison.
- Whether either switch in section 3 helps.
- Whether grounding degrades with concurrent companies.
- First-attempt coverage on new research: the changes above act on the next
  research, not on stored rows.

## 9. Controlled live-test plan (needs your approval; none was run)

1. Companies: Abnormal and Starburst (the two with failed stages) plus Vanta as a control.
2. Ceiling: 3 companies x 5 stages x 2 = at most 30 requests, enforced by the
   existing `scripts/call_budget.py` ledger (fixed in code, not raisable, durable
   across a crash, isolated local database, no production writes).
3. Arms, same companies: default; `RESEARCH_COMPACT_ANSWERS=true`;
   `RESEARCH_GEMINI_THINKING_LEVEL=low`. Record per reply (now logged): chunks,
   supports, tokens, empty queries, seconds.
4. Decide from first-attempt grounding rate and accepted-field coverage, not
   from the number of companies completed.
5. Only then a concurrency check (2 versus 5 companies at once, same ceiling).
