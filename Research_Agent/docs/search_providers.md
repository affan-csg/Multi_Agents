# Exa or Serper instead of Google Search (off by default)

Switching the hybrid on in production: `DEPLOYMENT.md`, "Exa-Serper hybrid search".

`RESEARCH_SEARCH_PROVIDER=exa` (or `serper`) changes the three searching requests of the V2 research
pipeline (`search`, `search_b`, `recover`). Discovery, page reading, job discovery, scoring and
qualification stay as they are. Code: `src/csg/search_provider.py`.

| | Today | With a provider |
|---|---|---|
| Who decides the searches | Google, as many as it likes (20.5 per company on 30 Dec) | our code, at most 16 per company |
| Who reads the results | Gemini 3.8 Flash on Flex, with the Google Search tool | the same model on Flex, with no tools |
| What supports a value | Google's grounding records | sentences of the returned text that are about this company |
| Price of a search | $14 per 1,000 after 5,000 free a month | Exa $7 (or $4, `lite`), Serper $1 per 1,000 |

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `RESEARCH_SEARCH_PROVIDER` | unset (Google) | `exa`, `serper` or `hybrid`; needs `RESEARCH_PIPELINE=v2` |
| `EXA_API_KEY` / `SERPER_API_KEY` | unset | the provider's key |
| `RESEARCH_SEARCH_PERMISSION_CONFIRMED` | unset | providers whose terms a person has confirmed allow storing results, e.g. `exa,serper` |
| `RESEARCH_SEARCH_MAX_QUERIES` | 16 | searches per company, all stages together |
| `RESEARCH_EXA_SEARCH_TYPE` | `auto` | `lite` is the cheaper Exa search |

### The mix: `hybrid`

`RESEARCH_SEARCH_PROVIDER=hybrid` needs both keys and both permissions. For every company it sends at most 3
searches to Exa (two for leaders, one for funding) and the rest to Serper, 22 at most
(`HYBRID_MAX_QUERIES`; `RESEARCH_SEARCH_MAX_QUERIES` does not apply). No company is routed by whether it has
openings, so jobs-first is not needed.

It also stops leaders from being lost after they were found:

* A list of leaders a page confirmed only in part used to be set aside whole, and nobody in it was looked at
  again once another answer settled the field. Now each is held as an unconfirmed person and becomes a leader
  only when a page states them (`recovery.keep_every_leader`). `RESEARCH_KEEP_EVERY_LEADER=true` does the same
  for Google's searches; unset, Google's flow is unchanged.
* A person counts as supported when any returned page names them with that office at this company, not only
  the page the model cited, and when a team page has the name and the office on separate lines.
* Lines of an Exa page that name an office are given to the model when its short extract leaves them out.

* The reading request asks for everyone the results name, and a second short request reads only the results that
  name an office and lists the people (`people_prompt`, stage `search_people`): asked for thirty fields at once,
  the model left out people it had been given. Both answers pass the same rules, and without an answer the stage
  is what it would have been.

* **Targeted round** (`decision_makers.py`; offline tests only so far). Once the main answer is in, code looks at the
  three offices a staffing conversation needs: who runs the company, its technology and its recruiting. For one nobody
  holds, one given to two people, or a chief executive only a source over two years old names, it sends up to 3
  more Serper searches (LinkedIn and The Org profiles, or a search for the appointment). Their results are read
  first by the short request for people, which then also asks who does the hiring, down to a recruiter. With
  every office known nothing more is searched. If these searches fail, the stage is still complete.

Conflicting information, in the mix only (`RESEARCH_KEEP_EVERY_LEADER=true` applies the second and third to Google's flow):

* Somebody a result calls the former holder of an office at this company is left out, but only when a result
  confirms somebody else in it now. "Former CEO of another company" does not count. Otherwise both stay and the
  conflict is recorded, as before.
* An appointment more than a year old settles a dispute when every source for the other person is older than it.
* People the company's home page quotes are not its leaders: a title at another organisation, or somebody the home
  page alone names while the team page lists at least five others. They move to the field's history.
* Every headcount the results state is kept beside the stored one (`_headcounts`), and the page says "sources
  disagree". When the other figure would give a better tier, the run's `company_outcomes` says so
  (`tier_if_other_headcount`). The stored value, score and tier do not change.

One fix is for every flow, Google's too: "CEO of Acme India" is not the chief executive of Acme. It used to retire
the real one. Replaying the 40 companies changed no score and no tier.

Research saves what it finds. So without a key **and** a recorded permission, Google is used and the
company's record says why (`_v2.search_provider_not_used`). If the provider refuses or mostly fails, the
company falls back to today's Google flow.

## Rules that protect quality

* A value citing an address the search did not return is dropped.
* The model's own quotation never supports a value. Only text the provider returned, or a page we
  opened, can, under the acceptance rules every value already passes.
* A search snippet alone never makes a fact Verified (`source_text: search_snippet`).
* Evidence records which provider found it (`search_provider`) and what its text was (`source_text`).
* Serper returns snippets only, so up to 8 result pages are opened through the guarded reader. Exa returns
  page text, which is used when a page refuses us (`page_check.read_by`).
* Result text is untrusted data: the reading request has no tools.

## Permission to store results (not legal advice)

On 31 Dec 2026 the owner said that Exa and Serper have both confirmed permission for this use. Keep their written
answers with the project's records. `RESEARCH_SEARCH_PERMISSION_CONFIRMED` is unset by default, so nothing changes
until a person sets it. What their public terms said that day:

* **Exa:** its general terms do not allow copying or keeping content beyond temporary files unless agreed
  in writing.
* **Serper:** its terms (29 May 2024) allow downloading results for as long as the use case requires, and no
  ban on storage or marketing was found. It gives no accuracy warranty, and we carry the risk of the content.

## What it costs, on the usage page

Research > Settings > AI Usage & Cost shows Gemini, Google Search, Exa and Serper apart and together (searches,
tokens, retries, cost per company and per run). Each search attempt is one `api_usage` row: a search repeated after a
throttle or an outage is one request with a second attempt, and a failed one is counted at no cost. The price is the
one Exa or Serper reported with the answer, else the list price in `PRICES`. See DEPLOYMENT.md "AI usage monitoring".

## Measuring it on the 30 Dec companies

```bash
python scripts/search_provider_trial.py control     # free: Google's saved replies through today's code
python scripts/search_provider_trial.py rehearse    # free: made-up search results, tests the wiring only
python scripts/search_provider_trial.py run exa     # paid Gemini, needs EXA_API_KEY
python scripts/search_provider_trial.py run serper  # paid Gemini, needs SERPER_API_KEY
python scripts/search_provider_trial.py report
```

Every arm reads the same copies of the companies' sites, uses the same saved page-reading answer, and is
scored with the same job postings. It cannot write to the database. Every Gemini request is recorded in
`data/search_trial/spend.jsonl`; `--max-usd` sets a limit if one is wanted (the owner lifted the earlier $12 on 31 Dec
2026), and a failed request counts at its highest possible cost. Nothing a
provider returned is saved: the output holds counts, scores and yes/no comparisons.

A provider passes only if every Tier B/C company keeps its tier, verified facts do not fall and at least
95% of leaders are kept, all against the control.

Verified facts are counted twice. Our rules accept the page text Exa returns as a page that was read, which
Google's route has no equivalent of, so the pass mark uses the count without the provider's own copies.

## Measured result (31 Dec 2026, the 40 companies of the 30 Dec run)

Companies are not named here; the key is in `data/search_trial/name_key.md` (not in Git).

"Google" is the control: that run's saved replies through today's code.

| | Google | Exa (`auto`) | Serper |
|---|---|---|---|
| Cost per company | $0.438 | $0.198 | $0.103 |
| of which search / Gemini reading / other steps | $0.287 / $0.090 / $0.060 | $0.096 / $0.042 / $0.060 | $0.014 / $0.028 / $0.060 |
| 1,000 companies | $368 after free searches | $198 | $103 |
| Same tier (all / B and C) | control | 39 / 12 of 12 | 40 / 12 of 12 |
| Verified facts | 233 | 407 (431 with Exa's page copies) | 235 |
| Fields with a value | 1,044 | 1,107 | 974 |
| Google's leaders kept, and others found | 155 | 124 + 61 | 99 + 37 |
| Hiring fit has a value (Verified) | 16 (1) | 35 (1) | 27 (2) |
| Headcount within 25% of Google's | control | 23 of 39 | 25 of 39 |

* **Neither keeps 95% of leaders.** Exa keeps 80%, Serper 64%. Nine company sites that production could read
  now block the trial computer, so part of the "others found" was already stored on 30 Dec. In the 16
  companies looked at by name, Exa missed 17 leaders and found 30 that were not stored; Serper missed 34 and found 16.
* The one tier change is company A, D to C (30.9 to 40.9), on a funding figure Exa found. Same on a second run.
* A second run of 16 companies kept 57 of 74 leaders with Exa (56 the first time) and 40 of 74 with Serper (40),
  and every Tier B/C company kept its tier again.
* Both fill `stated_challenges`, `initiatives` and `business_model` less often than Google.
* Google was not run again, so how much its own answers vary from run to run is not known.
* Mixes, calculated from the same figures: Google where openings exist and Serper elsewhere $138 per 1,000;
  Exa where openings exist and Serper elsewhere $137. Both need openings checked before the searches.
* Gemini: $3.89 confirmed. Dropped connections are counted at their highest possible cost, which brings the
  ledger to $8.15 of the $10. Searches at list price: Exa $5.32, Serper $0.78, on free credits.

Limits: job openings are the original run's, because no provider changes how they are found, so the trial
compares hiring fit and scores, not openings. Fields marked "new" may be right or wrong; a person has to
check a sample.

## An independent list of decision-makers (31 Dec 2026)

Google's leaders are a poor yardstick: some have left, and some companies have none. `data/search_trial/decision_makers.json`
(not in Git) lists 47 people who run the company, its technology or its recruiting at 14 companies (all 12 Tier B/C,
companies A and B), taken from public pages by a separate search. It is made by hand, not complete,
and favours people a search can find. Google's arm holds 28 of the 47 (60%) with the fix above, 27 before, and
shows one former chief executive. The mix's own figure is unknown until a paid run: names were not saved. `run` now
reports it, as counts only.

## Leadership test of the mix (31 Dec 2026, free credit, no Gemini)

`python scripts/search_provider_trial.py people hybrid` sends the real leadership searches for the 40 companies
and uses a stand-in reader: it names one of Google's 155 leaders only where the text Gemini would be given names
them. It measures the search and our rules, not Gemini's reading, and nothing about headcount, funding or tiers.

| Leaders Google's arm has: 155 | Kept |
|---|---|
| Named somewhere in the results or our own page answer (upper limit, 15 different searches) | 149 |
| Paid Serper run / paid Exa run (real Gemini) | 99 / 124 |
| The mix before the matching fixes | 124 |
| **The mix now** | **135 (87%)** |

* Of the 20 missing, 7 were not in the results. The other 13 were, but not in a way our rules accept as stating
  the person, the office and this company; 9 of them are kept as unconfirmed people, not shown as leaders. One is
  the same person under a fuller name. More searches add at most one each.
* Not every baseline leader is right: three listed for one company are owners or staff of other firms.
* The same fix on Google's saved replies (`RESEARCH_KEEP_EVERY_LEADER=true`) adds leaders the company's own site
  names, with no request and no score change.
* Searches cost $0.0365 per company (3 Exa, about 15 Serper). With Gemini's reading at $0.028 to $0.042, as measured for
  Serper and Exa, and $0.060 for the other steps, that is an estimated $125 to $139 per 1,000 companies.
  The paid run below measured it.

## Paid run of the mix (31 Dec 2026, the same 40 companies)

Two runs. The first is the whole research of all 40 companies, **before** the second reading for people was added.
The second (`run hybrid --people-only`) repeats only the leadership searches with that reading, on the 37 companies
Google has leaders for; the free Serper credit did not allow a second whole run.

| | Google | The mix |
|---|---|---|
| Cost per company, first run | $0.438 | $0.130 (searches $0.035, Gemini $0.035, other steps $0.060) |
| Second reading, measured on its own | - | $0.012 |
| **1,000 companies, the sum of the two** | $368 after free searches | **$142** |
| Verified facts (without the providers' page copies) | 233 | 315 |
| Fields with a value | 1,044 | 1,003 |
| Same tier (all / B and C) | control | 37 of 40 / 11 of 12 |
| Leaders kept of 155, first run / with the second reading | - | 124 (80%) / **133 (86%)** |
| Other leaders found, first run / with the second reading | - | 176 / 173 |
| Hiring fit has a value (Verified) | 16 (1) | 27 (3) |
| Headcount within 25% / same funding amount / same HQ state | control | 24 of 39 / 18 of 23 / 35 of 38 |

* **95% was not reached.** Of the 31 leaders the first run lost, public searches showed 1 is held under a fuller name,
  5 are errors in Google's list (they left, or work elsewhere), 9 have a source for the office and 16 could not be
  confirmed either way. Without the 5 errors, and counting the fuller name, the mix keeps 130 of 150 (87%).
  Leaving out also the 11 still missing that nobody could confirm gives 130 of 139 (94%), a best case.
* The mix repeats Google's errors too: 4 of those 5 people are among the leaders it kept.
* Company A: the first run gave only a former CEO; the second reading adds the current one, and still lists both.
* Of 12 other leaders drawn at random, 7 have a public source, 5 could not be confirmed, none was shown wrong.
* No Tier B or C company fell to D. One went B to C (55.1 to 49.1), the score it gets with a headcount
  under about 30 where Google has 60. Companies A and B went D to C.
* 206 seconds per company (median). No search was refused and no Gemini request dropped.
* Gemini, all arms: $6.74 confirmed, $10.99 of the $12 counted. About 1 free Serper search is left.

## Final paid run of the mix (31 Dec 2026, the whole research of the same 40 companies)

| | Google | The mix |
|---|---|---|
| Cost per company | $0.438 | **$0.142** (Exa $0.020, Serper $0.015, Gemini $0.047, other steps $0.060) |
| 1,000 companies | $438, $368 after free searches | **$142** |
| Tier B and C companies in the same tier | control | 12 of 12 |
| Verified facts (without the providers' page copies) | 233 | 311 |
| Fields with a value | 1,044 | 997 |
| Decision-makers of the independent list | 28 of 47 | **38 of 47 (81%)** |
| of which named by a company source | 24 of 34 | 31 of 34 (91%) |
| Google's leaders kept, and others found | 156 | 132 (85%) + 198 |
| Companies with a leader / with a verified leader | 37 / 14 | 40 / 28 |
| Hiring fit has a value (Verified) | 16 (1) | 24 (4) |

* "Other steps" (finding the company, reading its site, qualification, drafting) is the 30 Dec run's measured average.
* **95% was not reached**: 81% of the whole list, 91% of the part a company source names. Most of the rest are recruiters
  only a profile or directory lists. One "former" chief executive counted as shown is listed with his present title.
* The one tier change is company A, D to C, as in every run.
* Weaker than Google: `stated_challenges`, `initiatives`, `business_model` and `technology_stack` are filled less often;
  verified headquarters 14 to 8; six companies have fewer verified facts, two of them Tier B.
* 895 requests: 720 searches answered, 38 attempts failed on a dropped connection and were asked again, none of the 40
  companies has a failed stage. Google ended one Gemini request itself after ten minutes (504); the single retry answered.
* A small run through the real path (`run_discovery`, live, database in memory, 4 new larger companies) worked from
  discovery to qualification and cost $0.184 a company: bigger sites to read, 3 of 4 qualified, discovery shared by four.

Two faults the run showed, both corrected for the mix only:

* A leader was lost when Gemini misspelt the address of a page the search returned. The person is now
  tied to a returned result, only if that result confirms the name and the office at this company (`relink_people`).
* A weak directory entry could place a company outside its run: a Tier B company came back as New York, while its own
  terms print an Atlanta address. An unverified headquarters elsewhere no longer takes a company out of a run when its
  own site prints a postal address in the run's states (`note_own_addresses`, `geo_scope.record`). A verified one still does.
  In a later live run the search found Atlanta by itself, so the rescue is covered by tests on the saved page, not seen live.
