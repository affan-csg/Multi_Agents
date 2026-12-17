# Headquarters evidence from more page shapes, and the Top N refill audit (2026-12-17)

Nothing here changes the evidence-warning thresholds, the evidence classes, grounding, scoring, tiers or
qualification. No Gemini or Hunter call was made; production was not written.

## 1. Headquarters: what was added

Before, the official-site pass could confirm an accepted headquarters only from one labelled line ("Headquarters:
Austin, TX") or a complete address in structured data. It now also **checks the accepted value** against what the
company's own pages say (`site_extractors.hq_statements`, `site_profile._confirm_headquarters`):

| shape | example (from the real pages) |
|---|---|
| a sentence about the company itself | "ActiveCampaign is headquartered in Chicago, with offices in ..."; "Our HQ is in New York City with hubs in ..."; "PathAI's Boston, MA headquarters ..."; "Headquartered in Boston with offices around the world, Recorded Future works with ..." |
| a labelled address (contact page or footer; one line per block is read as one address) | "Corporate Headquarters 11095 Viking Drive Suite 100 Eden Prairie, MN 55344"; "Shift5 HQ / 1100 Wilson Blvd, / Ste 2100 / Rosslyn, VA 22209" |
| a map marker | "New York HQ" |
| one Organization address in structured data (an object, a string, or a Place's address) or location metadata | JSON-LD `PostalAddress` with locality and region; `business:contact_data:locality` |

Rules (all tested in `tests/test_site_headquarters_support.py`, 33 tests):

* **Only an accepted value is checked.** An unaccepted headquarters is filled exactly as before; nothing here
  proposes a new place.
* A statement counts only if it says "headquarters", "HQ" or "head office" about the company (its name, "we", "our",
  or the company named in the sentence before "Headquartered in ..."). "Based in", "offices in", a press-release
  dateline, a job's location, a customer's or partner's headquarters, a regional office ("Northern European
  Headquarters") and "headquartered in the United States" do not count.
* It supports the accepted value only if it names **the same city and, where both name one, the same state**
  (`Mich.` = `MI`, `New York City` = `New York`). It is stored as a tier-1 first-party source beside the model's
  source, labelled with how it was read (`extraction: stated_headquarters:<shape>`, plus `:state_not_stated` when
  the page names the city only). The accepted value, its status, its verification and its other sources are not
  touched.
* **A page that states a different place as the headquarters adds nothing** and is recorded in
  `_site_profile.headquarters_check` (`status: conflict`, the pages and places). Several addresses in structured data
  are branches and are not read; a labelled address block in another city (a regional office) is not a conflict.

## 2. Result on the 47 companies (paired, same pages)

Method: one replay of the saved Gemini replies (no model call), pages read from the companies' own public sites
(the recorded copy is keyed by the address a site resolved to, so sites behind rotating CDN addresses miss it;
pages that were not recorded were fetched again with ordinary public GETs). Each company's headquarters is graded
**twice from the same run**: with the new first-party source and with it removed. The two differ only by this change;
earlier unpaired comparisons moved by up to two unrelated facts between runs because the readable pages differed.

| headquarters, 47 accepted | before | after |
|---|---|---|
| supported (first-party or grounded authoritative) | 21 | **30** (+9, none lost) |
| weak | 26 | 17 |
| conflict recorded (nothing added, nothing replaced) | - | 2 |
| accepted values changed or rejected | - | **0** |

Gained, by shape: sentence about the company 5 (ActiveCampaign, Cockroach Labs, Collibra, PathAI, Recorded Future),
labelled address 3 (Fortra, Shift5, ShipBob), plus Stord. Structured data and metadata confirmed 9 more companies
that were already supported by another source (they now have a first-party source too).

Still weak (17) and why:

| reason | companies |
|---|---|
| the site could not be read at all in this run (blocked or unreachable) | axonius, beyondtrust, bigid, copado, crashplan, id.me, pindrop, project44, root (9) |
| pages were read and none states a headquarters | calendly (press-release dateline only), chainalysis, dataiku (a dateline and a legal-entity list), finitestate, runwayml ("headquartered in the United States"), salesloft (6) |
| **the company's own pages disagree with the accepted value** | **dragos** (accepted Hanover, MD; the home and leadership pages say "headquartered in Washington, DC"; the About timeline says the new global headquarters opened in Hanover); **huggingface** (accepted New York; the privacy page gives the French entity's headquarters in Paris) (2) |

The two conflicts are findings for a person, not support: Dragos's pages disagree with each other, and Hugging
Face's legal text names the entity's seat. Both stay as they were.

Limits: a city-only sentence ("headquartered in Chicago") cannot confirm the state, so it is labelled
`state_not_stated`; a city name shared by several states (Columbus, Portland) is confirmed only by a page that is
about this company, but not disambiguated by it. The measurement used saved replies and 47 companies; it says
nothing about companies whose sites state headquarters in a shape not listed above.

## 3. Top N refill: audit

Checked against the code and its tests (`tests/test_top_n_refill.py` 28, `Outreach_Agent/tests/test_top_n_refill_import.py`
3, `tests/test_refill_postgres.py` 5 on real PostgreSQL):

| requirement | result |
|---|---|
| original selection and history unchanged | verified: the addition is its own append-only record; the write-once `advancement` row is byte-identical after apply; on a real PostgreSQL the selection guard (migration 019) still refuses a second selection beside any number of refills and does not refuse a refill |
| candidates are the next-ranked eligible Tier A/B | verified (rank order, Tier C/D and disqualified never proposed) |
| suppressed and recently exhausted excluded | verified (suppression list; a company whose three Hunter steps ran in the last 30 days with no usable address) |
| Hunter cost shown before confirming | verified in the API plan and the Dashboard dialog (0 with an email stored, up to 3 searches otherwise; month so far against the limit) |
| no automatic Hunter search | verified: planning reads only; the confirmation starts a contact job only for domains that need a search, and only with an approved count |
| approved count enforced by the server | verified: refused (400) below the worst case, refused (409) when the month lacks the searches, refused when the proposal changed |
| monthly quota respected | verified against a calendar month of recorded `api_usage` rows; on a real PostgreSQL the count compares real timestamps (month boundary, other call kinds and providers excluded) |
| replacements keep the right run | verified: candidates come from the run's own score rows; Outreach imports them under the same run, marked advanced |
| no duplicate campaign items | verified: adding a replacement adds one item to the existing campaign; repeating adds nothing |
| an empty slot can be refilled again | verified: a replacement searched in full with no usable email gives its place back |

Findings (none changed in this round; each is small and listed so you can decide):

1. **PostgREST's own query syntax is still unproven.** The refill reads `agent_job_checkpoints` with
   `job_id=in.(...)` and `api_usage` with `created_at=gte.<iso>`. The database side is now proven on real
   PostgreSQL through a SQL translation, but a PostgREST executable could not be installed here (the download was
   not permitted), so the HTTP syntax has not run against a real one.
2. `hunter_search_count_since` asks for up to 10,000 rows; Supabase's default row cap (1,000) would undercount a
   month with more than 1,000 searches. Irrelevant on a 25-search plan.
3. `list_run_checkpoints` reads the run's newest 100 job rows; a run with more than 100 jobs and records could miss
   the oldest refill. Not reachable in practice (the selection reader has the same limit).
4. Two confirmations sent at the same instant could both pass the check. The addition is idempotent (a domain is one
   domain; the union removes duplicates), but both would start a contact job for the same domains, which the 30-day
   guard then limits. The Dashboard disables the button while a request is in flight.
5. Re-running a resumed run's contact stage would also search refilled companies that have no completed lookup; the
   30-day guard makes that a no-op for any already searched.
