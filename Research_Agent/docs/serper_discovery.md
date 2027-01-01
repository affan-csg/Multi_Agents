# Company discovery with Serper, and the second leader search after the tier (1 Jan 2027, off by default)

Two switches that follow `cost_steps_4_5.md`. With neither set, nothing changes: Google Search finds the companies
and all three Exa searches are made during research.

| Step | Switch (service `multi-agents-research-worker`) | Needs |
|---|---|---|
| 6 | `RESEARCH_DISCOVERY_PROVIDER=serper` | `SERPER_API_KEY`, and `serper` in `RESEARCH_SEARCH_PERMISSION_CONFIRMED`; `EXA_API_KEY` with `exa` confirmed for the headquarters look-up |
| 7 | `RESEARCH_SECOND_LEADER_SEARCH_AFTER_TIER=true` | step 3's `RESEARCH_LEADERSHIP_AFTER_TIER=true` and the hybrid |

A switch that is set but cannot be used (no key, no permission) changes nothing else: Google is asked, and the run
says why (`discovery_search.serper_not_used`).

## Step 6: how companies are found

Code: `src/csg/discovery/serper_search.py`; the headquarters rule is in `src/csg/hq_lookup.py`.

1. **Search.** 20 fixed searches a turn: job boards our adapters can read, LinkedIn company pages, company lists and
   news. Each turn, and each run of a region, asks the next ones, so a region is not searched the same way twice.
2. **Read.** Gemini 3.8 Flash reads the results with no search tool and lists the companies they name. A company it
   names without a result is dropped. Half price when `RESEARCH_GEMINI_FLEX_STAGES` includes `discovery`.
3. **Leave out** who is no customer, and companies already stored (recognised by name, before a search is paid).
4. **Find the website**, one search per name. The same results usually say where the headquarters is.

After that nothing is new: duplicates, the free check of the company's own site, the region rules, research and scoring
are the same code as with Google.

### What the live test found wrong, and the rule that answers it

| Problem in the live test | Rule now |
|---|---|
| About half of the placed companies were IT consultancies or agencies | Gemini states what each company is; what the company says of itself on its own pages and LinkedIn page decides as well. LinkedIn's label "IT Services" alone only moves a company to the end of the queue, because product companies use it too |
| Very large companies came first | A company whose own LinkedIn page states more employees than the band Google is asked for (`size.sweet_max`, 3,000) goes to the end of the queue. It is never left out for that |
| Websites of namesakes, parents and press sites | A site counts only when the company's own LinkedIn page gives it, or its address is spelled like the name and its page names the company; any other address needs two pages of its own with the full name |
| A job's city taken for the headquarters | The place beside a name never places a company. It needs its own word or two publishers; otherwise Exa is asked once, and a company still not placed is left out. A company whose result names a city outside the region is not dropped for that; it is looked up last |
| Fewer companies than asked for | Further turns and rounds until the number is reached; then Google is asked for the rest, at most two rounds |

A run records what happened in its result under `discovery_search`: names read, how many were left out and why,
websites found, and why Google was asked if it was. The run page in the Dashboard says the same in words. Its searches are
in the usage log as `serper`, stage `discovery`. A company Google found to fill a run is recorded and judged as Google's
(`gemini_grounded_search`), not as Serper's.

## Step 7: the second Exa search for leaders

Code: `src/csg/leadership_check.py`, `pipeline_v2.provider_search`. One of Exa's three searches ("CFO COO president
...") returns further leaders and little else. With the switch it is made first thing in the second reading for
leaders, which Tier D companies do not get.

* It is made during research after all when no result so far states how many people the company employs, because
  headcount is scored; in the live test it was the only source of one for 2 of 40 companies.
* Made later, it gives the same leaders on the same evidence, and its pages also prove other facts, as in step 3.
* `_v2.leadership_check` says `searches_waiting`, `searches_made` or `searches_not_made`. A later run that scores the
  company higher, or a restart, makes it.

In the live test, leaving it out for Tier D kept 268 of 271 verified facts and lost up to 16 of 226 leaders, all at
Tier D companies.

## Offline checks

No paid request was made for any of this.

**Discovery**: the answers recorded in the live test for Georgia (275 names, 150 website searches) were put through the
new code.

* All 31 companies judged by hand as fitting pass the filters and 30 are placed. The other one is held back because its
  sources contradict each other.
* Left out: 30 consultancies or agencies, 16 without a provable website, 4 that are not companies.
* 24 of the 54 accepted are still companies that do not fit. The test did not ask Gemini what each company is, so the
  filter that should catch most of them could not be replayed.

**Step 7, with all seven switches on**: the 40 companies of 30 December, with made-up search results from our own stored
evidence, against the behaviour with every switch off. Steps 1 to 5 are included, so most of the difference is theirs.

| | Today | Steps 1 to 5 | All seven |
|---|---|---|---|
| Tiers | 10 B, 2 C, 28 D | the same for all 40 | the same for all 40 |
| Leaders, Tier B and C | 51 | 51 | 51, the same people |
| Leaders, Tier D | 109 | 82 | 83 |
| Verified facts, Tier B and C | 111 | 108 to 111 | 112 |
| Verified facts, Tier D | 230 | 228 | 229 |
| Provider searches | 754 | 702 | 682 |

Of headquarters, headcount, revenue, funding, industry and description, none was lost or changed; one company gained a
headcount and one a description. Small differences between runs come from result pages, which are opened live. The
second search waited for 28 of the 40 companies here and was made at once for the rest, mostly for want of a headcount
in the made-up results; in the live test the other searches stated one for 39 of 40.

This shows what the code does with an answer, not how well Gemini answers or what a live search returns.

## Cost

Calculated before the live runs, per 1,000 companies in the region at list price, all seven steps on:

| | |
|---|---|
| Research, after steps 1 to 5 | $81.2 |
| Step 7 | -$5.6 |
| Qualification and drafting | $4.4 |
| Discovery and headquarters with Serper | $8 to $14 |
| **Total** | **$88 to $94** |

Discovery with Google was $29 per round plus $5.50 to $10 for look-ups, which gave $120 to $122 with one round and $151
to $154 with two. The range for Serper comes from the recorded test: $0.22 of searches and reading plus 28 to 33 Exa
look-ups, shared over 30 fitting companies or over all 54 accepted.

* While Google's free 5,000 searches a month last, Google discovery costs almost nothing on the bill, so step 6 then
  **raises** the bill by a few dollars per 1,000. It pays once they are used up.
* Each round Google has to fill in adds up to about $29 per 1,000 at list price.
* If Gemini does not keep to one line (step 4), add about $5.
* About one company in five is assumed to reach Tier A to C (6 of 30 in the live run). More of them means more drafts and
  more second leader searches, so a better region costs more per 1,000.

## Live runs (1 Jan 2027, all seven steps on)

Two paid runs for Georgia through the real server, worker and Dashboard, on local databases that knew which companies
production already holds. No email, no Hunter search, nothing written to production.

| | Run 1 | Run 2 | Both |
|---|---|---|---|
| Eligible companies | 5 | 10 (one more was placed abroad by research and replaced) | 15 |
| Gemini (all but one request at the Flex price) | $0.300 | $0.483 | $0.783 |
| Google Search | $0 | $0 | $0 |
| Exa | $0.091 | $0.210 | $0.301 |
| Serper | $0.115 | $0.191 | $0.306 |
| **Total** | **$0.506** | **$0.884** | **$1.390** |
| Per 1,000 eligible | $101 | $88 | $93 |

* Discovery and the headquarters check came to $8.3 per 1,000. Run 2 took six of its companies from what run 1 had left.
* Run 1 cost more because two of five companies reached Tier C, and those get a draft and a second reading for leaders.
  Run 2 holds one draft fewer than it would have (the test's own daily limit stopped it, about $0.02), and one failed
  Gemini request whose cost is unknown.
* The last production run cost $190 per 1,000 companies in the region ($142 per 1,000 researched, a quarter of them
  outside it).
* Against that run: headquarters verified for 60% of companies (57%), leaders for 73% (73%), 9.5 verified facts a company
  (10.5; the company's LinkedIn address, which code reads from its site, makes up much of the difference).

Found and fixed: a stored company taken in again under its old address, whose page only points to the successor's site
(`aliases.signposted`, and the free check now also tries `www.`); "US" and "United States" read as two headquarters
(`geo_scope.same_place`); very large companies not put last.

## Who is left out before research, and which roles count (1 Jan 2027)

The two runs above let in companies outside technology, and a civil-engineering firm became the only Tier A because its
openings counted as software roles. Two corrections:

* **Roles** (`unrelated_roles` in `config/icp.yaml`, `Config.classify`; not behind a switch). Civil, mechanical,
  electrical, manufacturing, hardware and similar engineering titles, and trades, are no technical role. A title that
  names software, data, cloud, IT, QA, product, a device driver, solutions engineering or the like keeps its label. Of 2,511 stored titles 63 lose a technical
  label, none of them a software role. Scoring formulas and tiers are unchanged. Of the 12 stored companies with such a
  title, no Tier A to C company leaves that group; one Tier D company (one hardware opening) becomes disqualified.
* **Companies** (`src/csg/fit_screen.py`, `RESEARCH_DISCOVERY_CHECK_FIT`, free). Industry alone never decides: a company
  is left out when its front page, LinkedIn page or the search says it is another business *and* its openings could not
  bring it to Tier C, or none can be confirmed. If its job pages could not be read, two sources must name the other
  business. An IT services front page is enough for a company plain searches found. Gemini's reading also marks such
  companies, and they are looked up last.

Checked without paid calls: of 91 companies plain searches had found, 9 were left out, all rightly; of 13 of the 15 in the two
runs, the civil-engineering firm, a battery maker and a beverage company. 28 stored Tier A to C companies outside
software were labelled "another business" on purpose: the first version left out 8, because their job pages could not be
read in time, which is why unreadable pages are no proof now.

A third paid run, 10 Georgia companies, all seven steps and both corrections:

| | Run 3 | Runs 1 to 3 (25 companies) |
|---|---|---|
| Gemini / Exa / Serper | $0.603 / $0.175 / $0.188 | $1.386 / $0.476 / $0.494 |
| **Total** (Google $0) | **$0.966** | **$2.356** |
| Per 1,000 eligible | $97 | $94 |
| Tier A to C | 4 of 10 | 8 of 25 |

None of the unsuitable companies came in: the search marked six and all stayed at the end of the queue, so the check
itself had nothing to remove. One of the 10 builds on Microsoft Dynamics and may be a consultancy; its page does not say so. Headquarters verified for 5 of 10
(production 57%), leaders for 8 of 10 (73%), 11.2 verified facts a company (10.5). The test's spending limit stopped one
second reading for leaders (about $0.01): `RESEARCH_RUN_MAX_USD` sets aside $0.30 for each request in progress, so a
limit close to the expected cost stops requests early.

## What a larger run can show

Twenty-five companies are a small sample. How often Google is still needed when a region runs low, how the share of
Tier A to C companies moves the cost, and how many companies fit, need a run of 40. Look at `discovery_search`, the
companies left out by location and the websites chosen.
