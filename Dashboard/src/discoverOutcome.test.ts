import { describe, expect, it } from "vitest";
import { formatCompanyOutcome } from "./discoverOutcome";
import type { CompanyRunOutcome } from "./agents/research";

describe("formatCompanyOutcome", () => {
  it("reports an already-qualified duplicate without calling it a scoring failure", () => {
    expect(formatCompanyOutcome({
      domain: "acme.example",
      outcome: "duplicate",
      reason: "qualified_in_prior_run",
      matched_by: "domain",
    })).toEqual({
      tone: "info",
      message: "acme.example: not reprocessed; already qualified in an earlier run.",
    });
  });

  it("labels the new exclusion reasons", () => {
    expect(formatCompanyOutcome({
      domain: "acme.example", outcome: "duplicate", reason: "researched_in_state", matched_by: "domain",
    }).message).toBe("acme.example: not reprocessed; already researched in this state.");
    expect(formatCompanyOutcome({
      domain: "acme.example", outcome: "duplicate", reason: "same_search_unlocated", matched_by: "name",
    }).message).toContain("already found by this region's search (no known state)");
  });

  it("distinguishes a score with missing job data from a skipped score", () => {
    const outcome: CompanyRunOutcome = {
      domain: "acme.example",
      outcome: "scored",
      reason: "score_created",
      job_data_available: false,
      job_data_reason: "no_confirmed_job_signal",
    };
    expect(formatCompanyOutcome(outcome)).toEqual({
      tone: "info",
      message: "acme.example: scored without usable job data (no confirmed current job signal).",
    });
  });

  it("shows the actual scoring exception", () => {
    expect(formatCompanyOutcome({
      domain: "acme.example",
      outcome: "failed",
      reason: "pipeline_error",
      error: "ValueError: invalid score input",
    })).toEqual({
      tone: "error",
      message: "acme.example: scoring failed (ValueError: invalid score input).",
    });
  });

  it("reports successful scoring directly", () => {
    expect(formatCompanyOutcome({
      domain: "acme.example",
      outcome: "scored",
      reason: "score_created",
      job_data_available: true,
    })).toEqual({ tone: "info", message: "acme.example: score created." });
  });
});

describe("formatCompanyOutcome: how job discovery concluded", () => {
  const scored = (extra: Partial<CompanyRunOutcome>): CompanyRunOutcome => ({
    domain: "acme.example", outcome: "scored", reason: "score_created", job_data_available: false,
    job_data_reason: "no_confirmed_job_signal", ...extra,
  });

  it("names the new reasons a company was not researched again", () => {
    const duplicate = (reason: string) => formatCompanyOutcome({ domain: "acme.example", outcome: "duplicate", reason } as never).message;
    expect(duplicate("researched_in_region")).toContain("already researched for this region (wherever its headquarters is)");
    expect(duplicate("same_company_in_batch")).toContain("the same company as another one found in this run");
  });

  it("says why a company was scored without job data, by outcome", () => {
    expect(formatCompanyOutcome(scored({ job_discovery_outcome: "incomplete_sources_inaccessible" })).message).toBe(
      "acme.example: scored without usable job data (job discovery was incomplete: no open role was confirmed " +
      "(a source may have been unreadable, or the web search was not run)).");
    expect(formatCompanyOutcome(scored({ job_discovery_outcome: "no_open_jobs_found" })).message).toContain("no open roles were found");
    expect(formatCompanyOutcome(scored({ job_discovery_outcome: "failed_technical_error" })).message).toContain("failed with a technical error");
  });

  it("says how many unverified leads were kept and not counted", () => {
    expect(formatCompanyOutcome(scored({ job_discovery_outcome: "incomplete_sources_inaccessible", unverified_postings: 2 })).message)
      .toContain("2 unverified leads kept, not counted");
    expect(formatCompanyOutcome(scored({ unverified_postings: 1 })).message).toContain("1 unverified lead kept, not counted");
  });

  it("never shows a raw slug, and an older outcome reads as before", () => {
    const text = formatCompanyOutcome(scored({ job_discovery_outcome: "incomplete_sources_inaccessible" })).message;
    expect(text).not.toContain("incomplete_sources");
    expect(formatCompanyOutcome(scored({})).message).toBe("acme.example: scored without usable job data (no confirmed current job signal).");
  });
});
