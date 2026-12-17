# Core-fact evidence: what was measured and what changed (2026-12-17)

Question: why do 37 of 47 real Tier A/B companies carry `research_evidence_weak`, and can the first pass
collect stronger evidence for the 12 core facts **without** relaxing any rule? The warning calculation
(`handoff.MIN_SUPPORTED_SHARE = 0.40`, `MIN_CORE_COVERAGE = 0.75`), the evidence classes, grounding, page
confirmation, scoring, tiers and qualification are unchanged.

## Method

`scripts/replay_evidence.py` replays saved Gemini replies through the real research code
(`scripts/replay_all.py`: only the model is replaced by the saved answer; no model call, no database, no contact
lookup) and grades every core fact the way the hand-off does. Corpus: the saved reply journals of the 47 Tier A/B
companies of the Georgia, Midwest and East Coast runs (read from production with GET requests only, kept in the
git-ignored `data/replay/production_2026-12/`). Web pages are recorded once and replayed (`--cassette`), so
"before" (the code at the start of this work) and "after" read identical pages. The first recording made ordinary
public page requests to those companies' sites and cited pages; nothing else left the machine.

## Why a core fact is weak (before)

564 core slots (47 companies x 12): 493 accepted, **111 supported (20%)**, 369 weak. Of the weak ones, per fact,
what stops a source from settling the claim:

| blocker | facts |
|---|---|
| the cited source is not trusted (tier 4: aggregators such as graphiq, tracxn, multiples.vc, akta.pro, dealroom) | 209 |
| the source is trusted but the model's confidence is low | 97 |
| a database (PitchBook, Crunchbase...) never settles a claim alone | 36 |
| both of the first two | 13 |
| no evidence item stored | 7 |
| an editorial source that cannot settle this kind of claim | 4 |

So the gap is **which sources the first pass cites**, not how they are graded. The prompt already ranks sources
(company site, then filings and releases, then reputable business sources, then others); a stronger prompt cannot be
measured offline and a changed prompt would bump `ENRICH_REQUEST_VERSION`, re-opening stored research for new paid
calls, so it was not changed.

## What changed

The official-site pass read the company's own pages but dropped what they stated whenever the model had already
accepted the same field. A web address or headquarters the model took from an aggregator therefore stayed "weak"
although the company's own page said the same thing. Now (`site_profile._support_accepted_value`) the page's
statement is stored beside the model's as a first-party source, **only** when:

* the field is single-valued and a page states it word for word: the web address (same host) or the headquarters
  (same city, and the same state when both name one);
* the model already accepted it and the page states the **same** value.

A different value adds nothing (it is neither a source for the accepted value nor a correction); the accepted
value, its status, its verification and its other sources are untouched; services and descriptions are not given
a first-party source (free text and lists are never "the same", and they are the fields compared for conflict).
`tests/test_site_first_party_support.py` pins this.

## Result (47 companies, identical pages)

| | before | after |
|---|---|---|
| core facts supported (of 564 slots) | 111 | **140** (+29, none lost) |
| web address supported | | +24 (14 still not; the reasons were not broken down: no canonical address on the page, or the page could not be read) |
| headquarters supported | | +5 (27 still not; reasons not broken down: the pass finds an address only in structured data or a "Headquarters:" line, or the page names another place) |
| median supported facts per company | 9 | 10 |
| median supported share | 26.5% | 28.6% (best company 47%) |
| companies flagged `research_evidence_weak` | 40 | **40** |
| companies flagged `research_coverage_low` | 0 | 0 |

25 companies gained at least one supported core fact. The warning count did not move: the share is computed over
every accepted fact (about 36 per company, most of them optional extras), and this change touches two of them.
Production counted 37 flagged; the replay of the same companies gives 40. The difference was not investigated.

## Not done, and why

* **Headquarters from more page shapes** (contact and about pages that state an address in prose): the largest
  remaining own-site gain (27 weak); a measurable offline change to `site_extractors`, not made yet.
* **A better source for revenue, funding, headcount, classification, industry and category**: needs the model to
  cite different pages. Not measurable offline; needs one approved live test on a few companies.
* **The warning calculation**: unchanged, as requested. Whatever is decided about it, these are the facts the
  decision should rest on.
