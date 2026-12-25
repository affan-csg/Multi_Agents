# Alternative sources for blocked pages + discovery prioritization

**2026-12-24. Offline, public HTTP GETs only. No Gemini/Hunter credits, no
production writes, no commit/push/deploy. No access-control circumvention, no
weakened evidence standards, no scoring-formula change.**

Two work streams the owner requested after holding the 89-company live run.
Probe scripts saved under `data/phaseF_trial/alt_source_probe/`.

---

## Work stream 1 — legitimate alternative sources for 403 pages

### 1.1 Scope: the real blocked population is 19, not 46

From the stored `_ats_detection` across all 89 stuck companies, **19** are
persistently blocked (Cloudflare ×10, Sucuri ×2, others). The "46" figure from
Phase A counted live-run 403s including transient ones. Of the 19, **1** already
has a known alternative source on record (aderant → a Workday board).

### 1.2 Tested every legitimate route — all already covered or unavailable

I probed the four source types the owner named, with public GETs:

| Route | Result on the 19 blocked companies |
|---|---|
| **Official ATS public APIs** (Greenhouse `boards-api`, Lever `v0/postings`, Ashby `posting-api`), token guessed from the name | **0 of 19** have a guessable public board. These APIs are on the ATS's own host (not behind the company's Cloudflare), so they *would* work — the companies simply don't have a name-guessable board. **And the pipeline already probes these** (`PROBEABLE_PROVIDERS`, `_probe_boards_ranked`, detection step 2). Nothing to add. |
| **robots.txt / sitemap.xml public feeds** | bakkt: sitemap 200 but **0 job URLs**; cove.tools, taxslayer: robots+sitemap **also 403** (site-wide block); logility: unreachable; carestreamdental: sitemap lists **product** pages, no jobs; aderant: sitemap itself 403. **No usable job feed on any.** |
| **Employer-linked portals / ATS subdomains** | The pipeline already follows any board link a readable page or a cited source carries (`detect_for_company` leads/cited paths). A blocked company gives no readable page to carry one. |
| **Accessible employer subpages** | The blocking is site-wide (robots.txt itself 403s on several), not just `/careers`. No accessible subpage to fall back to. |

### 1.3 Honest conclusion: no missing legitimate source

**For the 19 blocked companies there is no legitimate alternative source the
pipeline is not already trying.** The ATS-API probe, cited-link following, and
careers-host fallbacks are all implemented and exhausted; sitemaps/feeds carry no
jobs; the blocks are site-wide. The only ways to reach these pages would be to
circumvent the access control (forbidden) or to have the company publish a board
on a guessable host (outside our control).

**No code change is warranted here — inventing a probe that returns nothing on
the entire blocked population would be change for its own sake.** The genuine
remedy is a rendering/residential-egress bypass, which *is* a form of
circumventing bot controls and is therefore explicitly out of scope.

---

## Work stream 2 — discovery prioritization toward technical hiring

### 2.1 Measured the problem: it is real but small

From stored `open_roles` across the 89, classified with `config.classify`:

| | count |
|---|---|
| ≥ 1 technical role | **63** |
| all non-technical (sales/ops/support only) | **6** (decisely, ingomoney, …) |
| no roles reported | 20 |

So **63 of 69 companies with roles (91%) already surface technical hiring** —
discovery is mostly doing the right thing. The sales-only case the Phase F trial
hit (carnow) is **real but rare (~6–9%)**. The improvement is therefore a
marginal tightening, not a transformation — stated plainly so the gain is not
overclaimed.

### 2.2 Change applied: discovery prompts prioritise current technical hiring

`web_search.build_discovery_prompts` (the only place the ICP tells the search
model what to surface) now:

- Query 1: asks for companies that **build software and employ an engineering
  team** in the priority areas (was: "working in <areas>").
- Query 2: asks for companies **with open ENGINEERING and technical roles right
  now**, and adds an explicit negative — *"must be hiring for
  technical/engineering positions, not only sales, marketing, support or other
  non-technical roles."*

This steers discovery away from the ~6 sales-only hirers without narrowing the
geography or size band. It is formula-neutral: it changes *what is discovered*,
never how a company is scored. The golden-prompt test was updated to the new
text; `test_regions.py` content assertions still pass.

**Measurability caveat (stated honestly):** a discovery-prompt change only takes
effect on a live Gemini run, so its yield cannot be measured offline. It is
prepared and evidence-motivated (the 6 measured sales-only cases), not an offline
before/after number. It will be validated whenever the next live discovery runs.

### 2.3 The classification fix (from Phase F) is the measurable half

The engineering-leadership classification fix shipped in Phase F
(`"engineering"` added to `software_dev` fallback keywords) is the *measurable*
technical-relevance improvement: it rescues genuinely-technical hirers whose
openings are engineering-leadership titles, across all 186 companies on rescore,
while leaving the 6 sales-only companies correctly disqualified. Verified by
`tests/test_phase_f_extraction.py`.

---

## Tests

- Updated: `tests/test_discovery_exclusion.py` golden prompts to the new text.
- Relevant suites (discovery, regions, classification, scoring, ATS): **146 passed.**
- Full Research suite: **4124 passed, 157 skipped, 0 failed** (test count
  unchanged — only the golden prompt text was updated, no new/removed tests).

## Net

- **Blocked pages:** no legitimate source is being missed; the pipeline's ATS-API
  probe + cited-link following already cover every legitimate route, and the 19
  blocked companies have none publicly reachable. Documented, not papered over.
- **Discovery:** prompts now prioritise current technical/engineering hiring and
  exclude sales-only hirers — a real but marginal gain (~6 companies), plus the
  measurable engineering-leadership classification fix.
- Nothing circumvented, no evidence standard weakened, no scoring formula changed.
