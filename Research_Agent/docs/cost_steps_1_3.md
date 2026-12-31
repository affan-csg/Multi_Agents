# Three cost steps after the hybrid (31 Dec 2026, off by default)

Starting point: the live 40-company hybrid run of 1 January, $5.70, or $142.4 per 1,000 companies at list
price ($115.4 while Google's 5,000 free searches a month cover discovery). Each step has its own switch.
With none set, nothing changes. Nothing here was run against the paid services yet.

| Step | Switch | Service | Calculated saving per 1,000 |
|---|---|---|---|
| 1 | `RESEARCH_GEMINI_FLEX_STAGES=discovery,qualify` (needs `RESEARCH_GEMINI_FLEX`) | `multi-agents-research-worker` | $3.20 |
| 1 | `OUTREACH_GEMINI_FLEX=true` | `multi-agents` | $3.43 |
| 2 | `RESEARCH_V2_LEGAL_PAGE_CHARS=2000` | `multi-agents-research-worker` | $2.15 |
| 3 | `RESEARCH_LEADERSHIP_AFTER_TIER=true` (needs the hybrid) | `multi-agents-research-worker` | $9.29 |
| | all | | **$18.07: $124.3 at list price, $97.4 after free searches** |

The savings are that run's own usage rows priced again, not a measurement. They assume every first request is
answered by Flex and the same share of Tier D companies (28 of 40).

## Step 1: Flex for discovery, qualification and drafting

Code: `src/csg/flex.py`, `discovery/web_search.py`, `qualify.py`; Outreach `llm.py`.

* Same model, prompt and acceptance rules; half the token price. Searches cost the same.
* Only the first attempt is Flex. If it fails or is too slow, the standard service is asked, with all the
  retries it has today. A quota stop is respected, not retried.
* Usage is priced as Flex only when the reply itself says Flex served it. A Flex request that was given up on
  is recorded with an unknown cost, because Google does not say whether it charges for it.
* Drafting is Flex only inside a background import, waited for at most 90 seconds
  (`OUTREACH_GEMINI_FLEX_TIMEOUT_SECONDS`). After one slow or failed answer the rest of that import is
  standard, so Research never gives up on the import. Drafts a person asks for, and replies, stay standard.
* Discovery and qualification can take longer: `RESEARCH_GEMINI_FLEX_TIMEOUT_SECONDS` applies (15 minutes).

## Step 2: shorter privacy and terms pages

Code: `discovery/pipeline_v2.py` (`is_legal_page`, `legal_lines`). A page whose address is a privacy, terms or
cookie page is sent as its opening (2,000 characters) plus the sentences that say who the company is, where it
is or what it does. Every other page is sent whole. Quotations are still checked on the full page, and whether
pages have changed is still judged on the full text.

Measured on the 31 saved sites that could be read: 19.4% less page text, and 1 of 538 facts no longer has its
sentence in what is sent (a description of the business model). A plain cut at 2,000 characters lost 23 to 27,
two of them headquarters, and was rejected.

## Step 3: the second reading for leaders waits for the tier

Code: `leadership_check.py`, `pipeline._check_leaders`. The hybrid reads a company for its leaders twice: in
the main answer, then with up to three targeted searches and a second short request. With the switch, the
second reading waits until openings are known and the tier can be worked out.

| Company | Second reading |
|---|---|
| Tier A, B or C | made, in full, under the same rules |
| Tier D, but another published headcount would lift it | made |
| Tier D because research verified nothing, or job discovery hit a technical error | made |
| Any other Tier D | left out |

* Who leads a company is not a scoring input, so no score or tier can change.
* What the main answer found stays. `_v2.leadership_check` records `done`, `skipped` or `failed` and why;
  `tier_d_openings_unconfirmed` marks a Tier D company whose openings could not be confirmed (23 of the 28).
* The pages opened for people also prove other facts of the main answer. When the reading is made later, the facts
  still on the model's word are judged again with those pages (`leadership_check._prove`), by the same rules, and only
  their proof can change. For a Tier D company those pages are not opened, so a few of its facts stay Unverified. After
  a restart the main answer is no longer in memory and this is left out.
* A later run that scores the company higher makes the reading then, with or without the switch. A rescore alone
  does not.
* Counts are in the run result (`leadership_checks`) and each company's outcome.
* Research started for one company, and any run on Google, Exa alone or Serper alone, is unchanged.
* First results wait in memory only, never in the database. After a restart the searches for people are made
  again for the companies that need them.

### Offline comparison, the same 40 companies

Search results and answers were made up from our own stored evidence, so this shows that moving the reading
changes nothing. It does not show what the real model would answer.

| | During research (today) | After the tier |
|---|---|---|
| Tiers unchanged | 40 of 40 | 40 of 40 |
| Tier B/C companies keeping their tier | 12 of 12 | 12 of 12 |
| Leaders held | 160 | 160, the same people |
| Verified facts | 282 | 281 |
| Fields with a value | 1,042 | 1,043 |
| Headquarters, headcount, company type | | the same for all 40 |

**Correction (final review).** The "Verified facts" row is the research summary's own count and understated the
effect. Counted as the company page shows it, 12 facts of 10 companies went from Verified to Unverified, with the same
value. For companies that get the later reading this is now repaired (see above); with all five steps on, Tier B and C
have as many verified facts as today (`docs/cost_steps_4_5.md`).

The one fact less in that row is a business category: same value, but it had been confirmed by a page opened for the second
reading. The one field more is a funding total: the follow-up search has room for another field when leaders wait.
Three companies noted one published headcount fewer; run again by themselves they were identical (a page had not
opened in time), and none changed a tier.

The comparison found three faults, all fixed and tested: a leader waiting for proof was not judged again, one
person could be shown twice ("Dr." and without), and names were added where the company's own site had already
settled its leaders.

**What is given up:** a Tier D company shows only the leaders of the main answer. In the saved replies of the live
run the second reading was the only source of 22 of the 208 leaders held for Tier D companies (11%).

## Switching it on

One step at a time, with a small run after each; compare cost, leaders and tiers in the AI Usage tab. A changed
variable needs traffic moved to the new revision (`DEPLOYMENT.md`). Removing the variable restores today's
behaviour; no database change is involved.
