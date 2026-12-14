# Unknown-ATS recovery: what is fixed, what is waiting, what needs a person (2026-12-15)

Scope: the 34 of 83 companies in the 2026-12-14 GA run with no confirmed job signal. Everything below is
derived from the stored detection records (`python scripts/unknown_ats_audit.py`, read only) plus the one
live check of ADP described under "How ADP was validated". No research, model, Hunter, Outreach or database
write was involved.

## What the pipeline can now do

| Limitation | Change | Where |
|---|---|---|
| ADP had no reader | **ADP Workforce Now** boards linked from a company's own careers page are read (list + detail JSON, paging, incomplete boards reported). | `ats/adp.py`, `tests/test_ats_adp.py` |
| Paycor, TriNet Hire | **Still detection-only.** No real response from either could be read, so no reader was built and neither is called supported. | `ats/diagnostics.UNSUPPORTED_VENDORS` |
| Script-drawn careers pages | A page that is nearly all script, or a careers page that showed no board anywhere, is opened once in a headless browser (Playwright, optional) and read like any other page; same ownership checks, address unchanged, ≤ 3 per company, never a refused host, a robots.txt-disallowed path, a non-public address or an off-site redirect. | `js_render.py`, `tests/test_js_render.py` (includes a real-browser test) |
| 403 / 401 / 429 | Refusal pages record the service in front of the site (Cloudflare, Akamai, ...); a blocked host records when it was refused and when it may be asked again; the fetcher honours one short `Retry-After` (GET and POST) and never retries a 403; nothing tries another way past a refusal. | `ats/diagnostics.py`, `http.py`, `source_access.py`, `tests/test_http_retry_after.py` |
| Older companies with no evidence | `csg redetect-ats` re-reads their sources (HTTP only, no model/Hunter/search) and **appends** the result to `research_outcomes._ats_redetections`; nothing already stored (ATS, hiring signal, scores, postings, contacts) is changed; a company whose source refused us recently is skipped until a cool-down passes. | `redetect.py`, `cli.py`, `tests/test_redetect.py` |
| Explaining a company | The company page and the audit read the newest of the run's record and the re-detections; "ADP (not yet re-checked)", an ambiguous-board label and the retry time are shown instead of "ATS unknown". | `source_access.py`, Dashboard `jobDiscovery.ts` |

### How ADP was validated

One company's own careers page (oversight.com) links
`workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=<GUID>`. That board's public JSON
(`.../careercenter/public/events/staffing/v1/job-requisitions`, `$top`/`$skip` paging, per-opening detail by
`itemID`; an unknown `cid` answers 404) was read, and the adapter was then run through the product's fetcher
against it: **6 of 6 openings read**, with title, place, employment type, date and description. Detection was
also run offline on that page's saved HTML and that saved JSON: it finds the board and the openings come
through job discovery as verified ADP-board openings (one is later held out as stale by the existing
posting-freshness rule, as it should be).

What could not be confirmed, so is not claimed: the address of a single opening's own page (the career center
is a script application; every ADP opening is therefore shown as a "Listing page"), a `ccId` career-center
selector, and the `workforcenow.cloud.adp.com` / `myjobs.adp.com` hosts (still "not supported").

A `cid` names no company, so an ADP board counts only when **exactly one** is linked from a page of the
company's own. A page linking several is recorded (`ambiguous_boards`) and none is accepted; a board only a
research source or a guess names is never accepted.

## The 34 companies

| Category (audit) | Companies | Cause | What happens next | Needs |
|---|---|---|---|---|
| `no_evidence_recorded` (20) | abnormal.ai, amperity.com, aware.com, beyond.ai, bluevoyant.com, firemon.com, glean.com, huntress.com, lumu.io, netspi.com, pendo.io, ramp.com, remitly.com, sailpoint.com, scalecomputing.com, servicetitan.com, tamr.com, tempus.com, velsera.com, whatnot.com | Researched before detection kept evidence. Their rows hold no careers page, no board and no ledger, so nothing can be said offline. | `csg redetect-ats --run <GA run>` (dry run, then `--apply`). Outcome per company is unknown until it is run. | Running it (live HTTP, so not done here). Automatic, no external access. |
| `adapter_available` (2) | oversight.com, riskonnect.com | Careers page links ADP Workforce Now. | Re-detect. **oversight.com**: board validated live (6 openings). **riskonnect.com**: its careers page answered 403 to every request made today (see below), so the board id could not be confirmed. | oversight: re-detect. riskonnect: the site must allow the read, or a person supplies the board address. |
| `unsupported_vendor` (1) | codoxo.com | Careers page links TriNet Hire. Its page also answered 403 today. | No change: no real TriNet Hire response was available, so there is no adapter. | A TriNet Hire board address and a response to validate against, or manual review. |
| `blocked_403` (2) | bark.us, bluefin.com | Every careers path answered 403 (bot protection). Each also has an unproven Rippling board (`bark-technologies-inc`, `bluefin-payment-systems`). | Not asked again inside a run; a later `redetect-ats` waits 72 h. The Rippling boards stay unconfirmed because nothing on the unreadable site can prove them. | **External:** access from the company, or a person opens the careers page and confirms (or rejects) the Rippling board. |
| `rate_limited_429` (1) | cardlytics.com | Its Workday board throttled us. | A short `Retry-After` is now honoured once; otherwise `redetect-ats` after the 1 h cool-down. | None; time. |
| `javascript_required` (1) | truststamp.ai | One script shell served at every address. | Opened in a browser on a worker with Playwright + Chromium. | A browser-enabled worker (`pip install "Research_Agent[render]"`, `playwright install chromium`). |
| `no_ats_found` (4) | greyorange.com, qgenda.com, whylabs.ai, wiz.io | Careers page read, no board or vendor named in its static text. | The "no board found anywhere" fallback opens the likeliest careers page in a browser. May still find nothing. | A browser-enabled worker; otherwise manual review. |
| `unproven_board` (1) | greenlight.com | A Lever board `greenlight` lists openings, but nothing shows it is the company's. | None, by design: a board that cannot prove its owner is never counted. | **Manual confirmation** that the board is theirs. |
| `board_read_roles_unconfirmed` (2) | kobiton.com, verusen.com | The board was read; research reported roles it does not list. | None: working as designed. | Nothing. |

Today's requests, so the record is straight: to validate adapters I made a handful of read-only GETs: the
three vendor careers pages (oversight.com answered; riskonnect.com and codoxo.com answered 403 on the first
try and again, once more each, with the product's own user agent), and the ADP public JSON for one board. I
did not go further on the two sites that refused.

## Deploying it

* No migration. `adp` is a new `ats_provider` value (the column is plain text); an older release cannot load a
  row that holds it, the same rollback caveat as UKG, Recruitee and Breezy (`tests/test_ats_provider_compatibility.py`).
* Browser rendering is off wherever Playwright is not installed; nothing else changes there. The worker image
  needs `pip install "Research_Agent[render]"` and `playwright install chromium` to use it.
* `_ats_redetections` is written only by `csg redetect-ats --apply` and is kept out of snapshot content.
