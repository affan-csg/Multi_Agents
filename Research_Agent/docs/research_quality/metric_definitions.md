# Research quality metric definitions (research-quality-v5)

Generated from `csg.research_quality`; do not edit by hand. **Diagnostic only:** no production code reads these metrics, and they do not affect scoring, qualification or hand-off.

## Grounding is not confirmation

- **Search-grounded:** Gemini returned a source URL and a support segment. The segment is the model's own wording; grounding alone never reads the cited page.
- **Page-confirmed:** the cited page was read and states the value: by the official-site crawl, or by page confirmation (leadership, identity, funding, headcount, hiring and technology claims). A page that merely loads confirms nothing.
- **Claim grades:** contradicted, page_confirmed, corroborated, date_unknown (a page states a present-tense claim but gives no date), grounded_only (unread or undecidable), historical (only out-of-date evidence states a present-tense claim) and unsupported (read, and not stated).
- **Freshness:** present-tense claims need evidence within a per-field window: leadership, headcount, revenue, ARR and total funding 365 days; headquarters, legal name, website, unstaged funding and technology 730; hiring statements 180; open roles 45. Founders, funding rounds, acquisitions and claims that name their own period are historical facts and do not expire.
- **Corroborated:** the identical normalized value is stated by 2 or more independent publishers, each tier 3 or better. Company-authored sources (own and parent domains, hosts sharing the company's name stem, press wires, SEC filings, LinkedIn company pages) count as ONE publisher. Unresolved redirect links never count. Free-text values rarely match exactly, so they are rarely corroborated. Syndication or copying between publishers cannot be detected because page text is not stored.

## Evidence classes (first match wins)

| Class | Definition |
|---|---|
| navigation_text | an accepted list value is a navigation, menu or cookie label |
| not_meaningful | a hiring-fit statement that names no hiring in a specific function and no staffing arrangement: careers-page copy or a count of remote roles. It is not counted as a verified or supported fact |
| contradicted | reconciliation or the outcome records disagreeing sources |
| contested | grounding validation rejected the field; the site crawl accepted it afterwards |
| historical_only | a present-tense fact that only evidence older than its freshness window states (see csg.freshness). The fact is kept; it does not count as supported |
| page_confirmed_corroborated | meets both page_confirmed and corroborated |
| page_confirmed | the cited page was read and states every value: read deterministically by the official-site crawl, or confirmed by page confirmation on a page of a publisher of tier 3 or better (or the employer's own current postings). It confirms the page says it, not that a third party agrees |
| corroborated | search-grounded only, but every accepted value is stated by sources from 2 or more independent publishers, each tier 3 or better |
| unsupported | page confirmation read the cited pages and none of them states any of the values |
| partly_unsupported | page confirmation read the cited pages and some values are not stated |
| grounded_authoritative | search-grounded only: one stored evidence item is tier 1-2, medium or high confidence and direct. NOT confirmed against the cited page |
| weak | anything else, including website instrumentation tags offered as a tech stack and customer names that nothing on the page ties to a customer relationship |

## Coverage and shares

- **Accepted fields:** status accepted_and_mapped or carried_forward.
- **Core coverage:** accepted core fields / applicable core fields. Core fields: official_website, headquarters, employee_range, company_classification, business_category, leadership, services, hiring_service_fit, revenue, funding, industry, description. Not-applicable fields leave the denominator; never-researched fields stay in it.
- **Supported share:** accepted fields in page_confirmed_corroborated, page_confirmed, corroborated, grounded_authoritative / accepted fields.
- **Beyond-grounding share:** accepted fields in page_confirmed_corroborated, page_confirmed, corroborated / accepted fields.
- **Credible current posting:** passes the production current-posting rules and its title is not a navigation label.
- **Target roles:** ceo, cto, cio, ciso, chro, vp_engineering, head_of_talent_acquisition (matched against research leadership titles).

## Grades

| Grade | Rule (checked in this order) |
|---|---|
| unreliable | any critical issue |
| strong | no critical and no major issue; core coverage >= 0.90; supported share >= 0.60; beyond-grounding share >= 0.30; at least 1 credible current posting or hiring_signal 'none'; at least 2 target roles identified |
| usable_with_review | no critical issue; core coverage >= 0.75; supported share >= 0.40 |
| weak | everything else |

## Severity

| Severity | Definition |
|---|---|
| critical | The stored data would produce a wrong decision, or put a false statement in front of outreach: a false disqualification, page junk accepted as a company fact, a hiring status that other stored evidence contradicts, or a qualification number the postings do not support. Any critical issue grades the company unreliable. |
| major | Materially degrades accuracy, coverage or targeting, but does not by itself assert a falsehood: inflated relevance, boilerplate urgency, lost postings, missing hiring data, unusable contacts. A major issue blocks the strong grade only. |
| minor | Information a reviewer should see, with no effect on the grade. |

## Issue codes

| Code | Severity | Exact trigger |
|---|---|---|
| hiring_evidence_conflict | critical | hiring_signal is 'none' or 'confirmed', no credible current posting exists, and the site crawl found job links or research accepted open_roles |
| disqualified_on_suspect_postings | critical | company status is disqualified, a navigation-label posting was scored, and no credible current posting exists |
| suspect_postings_scored | critical | a current (scoreable) posting's title is a site navigation label |
| navigation_text_accepted | critical | an accepted services/products/customers/target_customers/technology_stack value is a navigation, menu or cookie-banner label |
| qualification_unsupported_claim | critical | a number in the qualification text exceeds the count from title+department (practice areas) or from role text without benefits/EEO sentences (urgency) |
| unconfirmed_postings_scored | major | a scored careers-page listing has a title taken from its URL slug or has no posting date |
| hiring_data_missing | major | no credible current posting and hiring_signal is neither 'none' nor 'confirmed', although the site crawl or research indicates open roles |
| empty_ats_board_accepted | major | an ATS provider is recorded for the company, no stored posting came from it, and hiring_signal is 'none', 'confirmed' or empty (the board is not re-fetched) |
| live_postings_excluded_by_age | major | a posting stamped as on a live ATS board is excluded only because it is older than the 45-day limit |
| practice_relevance_inflated | major | technology-relevant reqs fall by at least max(2, 25% of current reqs) when description text is ignored, or a technology practice area has 3 or more extra reqs from description text and its title+department count is at most half the full-text count |
| urgency_from_boilerplate | major | urgency hits fall by at least max(2, 25% of current reqs) when benefits/EEO sentences are removed |
| grounding_rejection_overridden | major | a field rejected by grounding validation was later accepted from the site crawl |
| website_tags_as_tech_stack | major | technology_stack contains marketing-site instrumentation (e.g. tag managers, CMS) |
| qualification_unsupported_area_mention | major | the pain summary names a practice area that has no current req by title+department |
| qualified_without_verified_assessment | major | the company was qualified while its assessment was needs_review or unverified_pipeline, or had no assessment |
| irrelevant_contacts | major | at least one contact falls in an irrelevant role bucket |
| no_relevant_contact | major | contacts exist but none is rated high or medium relevance |
| contradicted_field | minor | reconciliation recorded sources disagreeing on an accepted field |
| structurally_unreachable_readiness | minor | the assessment cannot reach a higher readiness because no code path sets a required state |
| persona_substring_mislabel | minor | a decision-maker is labelled technical_executive without a CTO/CIO title |
| parent_or_acquirer_present | minor | research accepted a parent company |
| empty_grounding_stage | minor | a research stage's final result was ungrounded or empty (after any retry) |

## State attribution

The `companies` row keeps only the latest research. Each company report says whether that state belongs to the run (`run`), was replaced by a later pass (`overwritten_after_run`), had no research calls in the run (`not_researched_in_run`), or cannot be determined (`unknown`). Run-level grade and issue counts include only `run`.
