# Jobs-first research: offline replay and implementation plan (2026-12-29)

Status: **implemented, off by default (`RESEARCH_JOBS_FIRST`), not committed or deployed.** The
$0.19 estimate below does not hold under the safety rules adopted afterwards: see the last section.

## Method

The 40 companies of run `disc-172d589f6db9445983c2ec4b76789ef3` (Georgia, V2) were replayed through
the real research, job-discovery and scoring code. The model replies were the saved ones; the
database, Gemini and Hunter were blocked; public pages and job boards were read once and recorded.

- **Today's order:** all research replies, then job discovery.
- **Jobs-first:** only the own-site extraction reply, then job discovery.

Costs are the run's recorded per-company usage, recombined: token cost plus $0.014 per search query
(list price), with discovery included.

## Results

Job discovery: 16 companies with confirmed openings in both orders. One miss in the first pass
(polygon.io) did not repeat when the company was run alone; it is put down to the laptop sleeping
during that pass, and the clean result is used.

| Option | Researched in full | Per company | Tier changes | Verified fields lost |
|---|---|---|---|---|
| Today | 40 | $0.555 | - | - |
| Gate 1: openings confirmed | 16 | $0.251 | 0 | 45 of 258 |
| Gate 1, no recovery search | 16 | $0.197 | 0 | |
| **Gate 3: openings and could reach Tier C** | **11** | **$0.187** | **0** | |
| Gate 3, no recovery search | 11 | $0.150 | 0 | 1 of 95 on the 11 |

Under Gate 3 without recovery, the 29 companies not researched in full lose 68 verified fields
(description 12, headquarters 7, funding 4, others fewer). All are Tier D; the highest full-research
score among them was 31.7 (Tier C starts at 35).

## Limits of this evidence

- One run of 40 Georgia companies.
- Search-budget and prompt changes were not tested: they need new model replies.
- Replay against today's web matched production tiers for 34 of 40. Both orders used the same pages,
  so the comparison holds; the absolute scores differ.
- A company with no readable openings has a theoretical maximum of 36.8, only with every research
  field at its best. None came close here, so skipping it is not provably lossless in every case.
- 8 of the 24 companies without openings had a source that could not be read. That is "unreadable",
  not "no openings".

## Plan

1. **Reorder** (`discovery/pipeline_v2.py`, `discover.py`, `pipeline.py`): own-site extraction, job
   discovery, gate, searches for companies that pass, job discovery again with the research leads
   (no model cost), then scoring.
2. **Gate** (new `research_gate.py`): openings confirmed, and the best possible research values could
   reach Tier C. It calls the existing `scoring.evaluate`; no formula or threshold changes.
3. **Companies that do not pass:** keep what their own site stated; label them "Limited research: no
   current openings" (or "job sources unreadable"). Searched fields stay `not_searched`, never
   `searched_but_not_found`, so they can be completed later.
4. **Research fully** button on the company page, for a person who wants the full dossier.
5. **Recovery search:** keep it for companies that pass (the $0.187 option).
6. **Switch:** `RESEARCH_JOBS_FIRST`, off by default; turning it off restores today's order.

## Validation

1. Offline tests: gate boundaries, resume after a restart, unreadable sources, skipped fields stay
   re-researchable, switch off equals today's behaviour.
2. Repeat this replay on an earlier run's saved companies.
3. One paid run of about 10 new companies, $3 spending target, after approval.

## As implemented, and its validation

Rules added for safety: a blocked, unreadable, half-read or unconfirmed source is never read as "no
openings"; no job source found means full research (unless `RESEARCH_JOBS_FIRST_NO_SOURCE=limit`);
"no openings" is taken only from a careers page that says so in words. The last rule came out of the
replay: flexport.com (Tier C) links an empty Greenhouse board and lists its openings on its own
careers page.

| Saved companies | Researched in full | Limited | Qualified companies limited |
|---|---|---|---|
| 40 (the run above) | 38 | 2 (both Tier D) | 0 |
| 61 (older runs) | 60 | 1 (Tier D) | 0 |

On the 40-company run this saves about $1.07 of $22.18 (about 5%): **$0.53 per company, not $0.19.**
The replay machine is refused by some sites production can read, so it may understate the saving a
little. The $0.19 figure depended on skipping companies whose openings could not be established.

Remaining risks: research can find openings the job check did not (a company limited because its
openings cannot reach Tier C could have had more); a site can say "no openings" and still be wrong;
no paid run has tested the switch.

