import type { CompanyRunOutcome } from "./agents/research";

export interface FormattedCompanyOutcome {
  tone: "info" | "error";
  message: string;
}

const REASON_LABEL: Record<string, string> = {
  qualified_in_prior_run: "already qualified in an earlier run",
  already_disqualified: "already disqualified",
  suppressed: "on the suppression list",
  already_settled: "already in a terminal research state",
  researched_in_state: "already researched in this state",
  same_search_unlocated: "already found by this region's search (no known state)",
  researched_in_region: "already researched for this region (wherever its headquarters is)",
  out_of_region: "headquartered outside this run's region",
  same_company_in_batch: "the same company as another one found in this run",
  no_confirmed_job_signal: "no confirmed current job signal",
  no_open_postings: "no open postings were found",
  no_validated_current_postings: "no validated current postings were available",
  already_scored_in_this_run: "already scored in this run",
};

// How job discovery concluded, as a phrase for "scored without usable job data (...)".
const JOB_OUTCOME_PHRASE: Record<string, string> = {
  no_open_jobs_found: "no open roles were found",
  incomplete_sources_inaccessible:
    "job discovery was incomplete: no open role was confirmed (a source may have been unreadable, or the web search was not run)",
  failed_technical_error: "job discovery failed with a technical error",
};

function jobReasonOf(outcome: CompanyRunOutcome): string {
  const phrase = outcome.job_discovery_outcome ? JOB_OUTCOME_PHRASE[outcome.job_discovery_outcome] : undefined;
  const base = phrase
    ?? (outcome.job_data_reason
      ? REASON_LABEL[outcome.job_data_reason] || outcome.job_data_reason.replaceAll("_", " ")
      : "no usable current job data");
  const leads = outcome.unverified_postings ?? 0;
  return leads > 0 ? `${base}; ${leads} unverified lead${leads === 1 ? "" : "s"} kept, not counted` : base;
}

export function formatCompanyOutcome(outcome: CompanyRunOutcome): FormattedCompanyOutcome {
  const label = REASON_LABEL[outcome.reason] || outcome.reason.replaceAll("_", " ");
  if (outcome.outcome === "duplicate") {
    return { tone: "info", message: `${outcome.domain}: not reprocessed; ${label}.` };
  }
  if (outcome.outcome === "failed") {
    return {
      tone: "error",
      message: `${outcome.domain}: scoring failed${outcome.error ? ` (${outcome.error})` : ` (${label})`}.`,
    };
  }
  if (outcome.outcome === "scored" && outcome.job_data_available === false) {
    const jobReason = jobReasonOf(outcome);
    return { tone: "info", message: `${outcome.domain}: scored without usable job data (${jobReason}).` };
  }
  if (outcome.outcome === "disqualified") {
    return { tone: "info", message: `${outcome.domain}: disqualified (${label}).` };
  }
  if (outcome.outcome === "skipped") {
    return { tone: "info", message: `${outcome.domain}: skipped; ${label}.` };
  }
  return { tone: "info", message: `${outcome.domain}: score created.` };
}