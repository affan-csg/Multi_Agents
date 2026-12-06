# Phase 0: fixtures, call-count reconciliation and baseline

Metric definitions and grade thresholds are in [metric_definitions.md](metric_definitions.md),
generated from the code. All metrics are diagnostic only.

## Fixtures

| File | Content | In the repository? |
|---|---|---|
| `tests/research_quality_synthetic.py` | invented companies on `.example` domains, one per defect pattern | yes |
| `tests/fixtures/research_quality/public_boards_2026-12-05.json` | public job-board listing metadata (titles, dates, links) for real companies; no descriptions, no personal data | yes |
| `tests/fixtures/research_quality/reference_labels_2026-12-05.json` | hand-checked facts about the Latest Test run; no contact names or addresses | yes |
| `data/quality_fixtures/production_snapshot_2026-12-05.json` | scrubbed read-only export of production research (includes public executive names) | **no, local only** |

The local export is excluded by `Research_Agent/.gitignore` (`data/`), `.gcloudignore`
and `.dockerignore`. `export_quality_fixtures.py` refuses to write production data
anywhere else inside the repository. Tests that need it are skipped when it is absent
(for example in CI); set `CSG_QUALITY_SNAPSHOT` to point at another copy.

## Gemini call counts

Source: `api_usage` rows, counted by `call_kind`. An empty-grounding retry is its own row.

### Latest Test (`disc-78ff173b370e4ec092f7b85f41454b94`)

| Call type | Calls | Detail |
|---|---|---|
| `discovery_search` | 1 | no domain |
| `enrich_firmographics` (company research) | 24 | abnormalsecurity 5, anyscale 4, scale 5, vanta 5, wandb 5 |
| `qualify` | 1 | vanta |
| **Total** | **26** | no failures |

- **26** (first audit) is every Gemini call recorded for the run.
- **24** (first Phase 0 report) was the sum of the per-company research counters,
  which cover company research only.
- The 24 are 20 stage calls (5 companies x identity, financials, profile, gap fill)
  plus 4 empty-grounding retries. 2 retries recovered (scale and wandb profile);
  2 did not (abnormalsecurity gap fill, vanta financials). The first audit's
  "4 of 24 first attempts" should read 4 of 20.

### Queuing Testing (`disc-a38ef76ea9da452c8649ef6bcbca3252`)

| Call type | Calls | Detail |
|---|---|---|
| `discovery_search` | 1 | |
| `enrich_firmographics` | 23 | axonius 4, dataiku 4, datarobot 7 (1 failed), huggingface 4, starburst 4 |
| `qualify` | 1 | starburst |
| **Total** | **25** | |

The first Phase 0 report said **29** for this run. **That was wrong.** Four companies
were researched again on 2026-12-04, with no run id (axonius 5, dataiku 7,
datarobot 6, huggingface 7 = 25 calls), and that pass overwrote their `companies`
rows. The report summed the overwritten counters (25) plus starburst's 4, and
measured the 12-04 research as if it belonged to the 12-02 run.

The report now takes call counts from `api_usage` only, and marks each company's
research state as attributable or `overwritten_after_run`. Run-level grades count
attributable companies only. Phase 5 snapshots remove the underlying problem.

## Baseline under the finalized definitions

| | Latest Test | Queuing Testing |
|---|---|---|
| Companies / attributable | 5 / 5 | 5 / 1 |
| Grades (attributable) | 4 unreliable, 1 weak | 1 unreliable |
| Accepted fields (attributable) | 148 | 26 |
| Page-confirmed or corroborated (beyond grounding) | 5 (3%) | 1, plus 1 contested page read |
| Grounded, authoritative single publisher | 43 (29%) | 11 |
| Weak | 94 | 12 |
| Contradicted / navigation text | 3 / 3 | 0 / 1 |
| Corroborated by independent publishers | 0 | 0 |

In Latest Test 8 fields were read from the cited page; 3 of those 8 are navigation text.
The other 140 accepted fields rest on search grounding alone.

No company can currently grade `strong`: the pipeline rarely confirms anything beyond
grounding. That is the intended reading of the threshold, to be revisited after Phase 2.

## Token breakdown instrumentation

Thinking, search-tool and cached token counts are added to the existing `provider_call`
diagnostic event. Diagnostic only, no schema change, **not deployed**.
