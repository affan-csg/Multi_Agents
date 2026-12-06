# Phase 4 requirements: qualification and Outreach hand-off

Required safeguards recorded before Phase 4. **Status 2026-12-05: R1 and R2 are
implemented locally, undeployed** (`csg/handoff.py`, `HandoffStatus.tsx`,
`Server/tests/test_handoff_selection.py`); the text below describes the problem as
observed before. The Outreach Agent is unchanged. See
[implementation_2026-12-05.md](implementation_2026-12-05.md).

## R1 (required safeguard): a matched company must not be handed off

**Observed** (2026-12-05, invented data on a disposable database, the real Research
API functions and Outreach's real selection code): a run that only *matched* an
existing company, with no score and no qualification of its own, listed it with its
old tier; `company_detail` for that run returned `outreach_ready: true`; Outreach's
selection picked it, with `require_contact_email` on.

| Step | Where |
|---|---|
| matched companies are listed with their latest score's tier, flagged `existing_match` | `Research_Agent/src/csg/db.py` `get_run_matches`, `api.py` `run_companies` |
| detail for that run has no score or qualification, but `outreach_ready` follows from contacts alone | `api.py` `company_detail`, `models.py` `Prospect.compute_outreach_flags` |
| selection keeps rows by tier and requires only `outreach_ready` | `Outreach_Agent/src/outreach/research_client.py` `qualified_prospects` |

This contradicts the stated intent that a matched company is never re-handed to
Outreach. It is older than the lineage work. The lineage block does cover it when
the company's latest score is marked missing; it does not cover any other matched
company.

**Requirement.** Enforce in the Research API, which Outreach imports through:

1. a company listed only as `existing_match` is not outreach-ready for that run;
2. contacts alone never make a company outreach-ready: it needs a score in the run,
   recorded lineage, and a qualification that passed the Phase 4 gate;
3. the same rule in every hand-off artifact (company detail, JSONL, CSV);
4. a test that runs Outreach's selection against the Research responses.

Until then, importing a run that contains matched companies can bring them into
Outreach. Automatic hand-off runs inside discovery, so this applies to the next
run that has both matches and qualified companies.

## R2: the Dashboard does not explain a blocked company

The company-detail response carries
`handoff_blocked: {reason: "score_lineage_missing", contacts_withheld: n}` and run
results carry `lineage_missing`. The Dashboard reads neither, so a blocked company
shows "No contacts found yet." (`Dashboard/src/pages/research/CompanyDetail.tsx`),
which is misleading and invites another paid contact lookup.

**Requirement.** Show that hand-off is blocked, why, how many contacts are
withheld and what resolves it (a rescore that records lineage); show
`lineage_missing` in the run summary; do not offer "find contacts" as the remedy.

## R3: related, from the lineage work

- The block is per score. A company with an earlier recorded score in another run
  stays eligible through that run while showing its current stored research.
- Excel and PDF reports still list contacts for a blocked company (Excel marks it
  not outreach-ready). They are reports, not the Outreach import path.
