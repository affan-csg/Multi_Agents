import { describe, expect, it } from "vitest";
import { describeDiscoverResult, describeDiscoveryTarget } from "./discoverResult";

describe("describeDiscoverResult", () => {
  it("keeps partial and unavailable field results informational", () => {
    const result = describeDiscoverResult({
      discovered: 2,
      scored: 2,
      enrichment_summary: {
        "partial.example": {
          status: "partial",
          missing_fields: { employee_range: "Gemini omitted the field" },
          blocking_fields: { employee_range: "Gemini omitted the field" },
        },
        "unknown.example": {
          status: "complete_with_gaps",
          missing_fields: { funding: "No reliable information was returned" },
          blocking_fields: {},
        },
        "review.example": {
          status: "needs_review",
          missing_fields: { revenue: "Source URL missing" },
          blocking_fields: { revenue: "Source URL missing" },
          review_fields: { revenue: "Source URL missing" },
        },
      },
    });

    expect(result.tone).toBe("success");
    expect(result.message).toContain("partially researched");
    expect(result.message).toContain("completed with unavailable fields");
    expect(result.message).toContain("review.example: completed with unavailable fields");
    expect(result.message).not.toMatch(/needs? review/);
    // Field-validation text stays in field-level details/diagnostics, never
    // in the run summary (see prompt.txt section 3).
    expect(result.message).not.toContain("Source URL missing");
    expect(result.message).not.toContain("failed");
  });

  it("does not treat a historical field-level failure as an operation failure", () => {
    const result = describeDiscoverResult({
      discovered: 1,
      scored: 1,
      enrich_failures: { incomplete_result: 1, ungrounded_response: 1 },
      enrichment_summary: {
        "old.example": {
          status: "failed",
          failure_reason: "incomplete_result",
          missing_fields: { funding: "No reliable information was returned" },
          blocking_fields: {},
        },
      },
    });

    expect(result.tone).toBe("success");
    expect(result.message).toContain("partially researched");
    expect(result.message).not.toContain("operation failed");
    expect(result.message).not.toContain("incomplete_result");
  });

  it("reports a genuine Gemini quota failure as an error", () => {
    const result = describeDiscoverResult({
      discovered: 1,
      scored: 1,
      enrich_failures: { quota_exhausted: 1 },
      enrichment_summary: {
        "quota.example": {
          status: "failed",
          missing_fields: {},
          blocking_fields: {},
          failure_reason: "quota_exhausted",
        },
      },
    });

    expect(result.tone).toBe("error");
    expect(result.message).toContain("quota limit");
    expect(result.message).toContain("Enrichment did not finish");
  });

  it("presents the reported mixed run without internal validation codes", () => {
    const result = describeDiscoverResult({
      discovered: 4,
      scored: 4,
      // Shape produced by Research's present_discover_result: field-level
      // rejection is already needs_review, only a real timeout is failed.
      enrichment_summary: {
        "wiz.io": { status: "needs_review", missing_fields: {}, blocking_fields: {}, review_fields: {} },
        "snyk.io": { status: "needs_review", missing_fields: {}, blocking_fields: {}, review_fields: {} },
        "acme.io": { status: "needs_review", missing_fields: {}, blocking_fields: {}, review_fields: {} },
        "slow.io": { status: "failed", failure_reason: "timeout", missing_fields: {}, blocking_fields: {} },
      },
      enrich_failures: { timeout: 1 },
    });

    expect(result.tone).toBe("error");
    expect(result.message).toContain("4 companies discovered");
    expect(result.message).toContain("4 scored");
    expect(result.message).toContain("3 completed with unavailable fields");
    expect(result.message).toContain("request timed out");
    expect(result.message).not.toContain("ungrounded_response");
    expect(result.message).not.toContain("supporting URL");
    expect(result.message).not.toContain("failed;");
  });
});

describe("discovery found-versus-requested", () => {
  const base = { region: "GA", discovered: 100, scored: 100 };

  it("reports a reached target", () => {
    const result = describeDiscoverResult({
      ...base, discovery_target: 100, eligible_found: 100, discovery_shortfall: 0,
      discovery_rounds: 2, discovery_stop_reason: "target_reached", discovery_exhausted: false,
      excluded_before_discovery: { researched_in_state: 31, same_search_unlocated: 0, settled: 4 },
    });
    expect(result.tone).toBe("success");
    expect(result.message).toContain("Found 100 of 100 requested new companies (target reached)");
    expect(result.message).toContain("Skipped 31 already researched in this state, 4 already qualified, suppressed or disqualified");
  });

  it("says plainly when discovery is exhausted and how many are missing", () => {
    const result = describeDiscoverResult({
      ...base, discovered: 73, scored: 73, discovery_target: 100, eligible_found: 73, discovery_shortfall: 27,
      discovery_rounds: 4, discovery_stop_reason: "exhausted", discovery_exhausted: true,
    });
    expect(result.tone).toBe("success");                      // a short result is a result, not a failure
    expect(result.message).toContain("Found 73 of 100 requested new companies");
    expect(result.message).toContain("discovery exhausted for GA");
    expect(result.message).toContain("27 short");
  });

  it("names companies skipped for this region's own research and for being the same company twice", () => {
    const { parts } = describeDiscoveryTarget({
      region: "West Coast", discovery_target: 10, eligible_found: 10, discovery_stop_reason: "target_reached",
      excluded_before_discovery: { researched_in_state: 0, same_search_unlocated: 0, researched_in_region: 4,
        same_company_in_batch: 2, settled: 0 },
    });
    const text = parts.join(" | ");
    expect(text).toContain("4 already researched for this region, wherever their headquarters are");
    expect(text).toContain("2 that were the same company as another one found in this run");
  });

  it("keeps the unlocated-company exclusion apart from confirmed state matches", () => {
    const { parts } = describeDiscoveryTarget({
      region: "GA", discovery_target: 10, eligible_found: 10, discovery_stop_reason: "target_reached",
      excluded_before_discovery: { researched_in_state: 2, same_search_unlocated: 3, settled: 0 },
      unlocated_matches: 1,
    });
    const text = parts.join(" | ");
    expect(text).toContain("2 already researched in this state");
    expect(text).toContain("3 already found by this region's search with no known state");
    expect(text).toContain("1 company matched a stored company with no known state and stayed eligible");
  });

  it("names the companies left out for their headquarters, apart from those already researched", () => {
    const run = {
      region: "GA", discovery_target: 10, eligible_found: 10, discovery_stop_reason: "target_reached" as const,
      excluded_before_discovery: { researched_in_state: 1, out_of_region: 7 },
    };
    const reason = "headquartered in Connecticut, outside the states this run covers";
    const { parts } = describeDiscoveryTarget({
      ...run, left_out_by_location: Array.from({ length: 7 }, (_, i) => ({ domain: `c${i}.com`, reason })),
    });
    expect(parts).toContain("Skipped 1 already researched in this state");
    const text = parts.find((p) => p.includes("because of location")) ?? "";
    expect(text).toContain(`7 companies left out before research because of location: c0.com (${reason}); c1.com`);
    expect(text).toContain("c4.com");
    expect(text).not.toContain("c5.com");
    expect(text).toContain("; and 2 more");
    // One nothing could place in the region is counted and named with them.
    const unsure = describeDiscoveryTarget({
      ...run, excluded_before_discovery: { out_of_region: 1, headquarters_unconfirmed: 1 },
      left_out_by_location: [{ domain: "a.com", reason }, { domain: "b.com", reason: "headquarters not confirmed" }],
    }).parts.join(" ");
    expect(unsure).toContain("2 companies left out before research because of location");
    expect(unsure).toContain("b.com (headquarters not confirmed)");
    // One research itself placed elsewhere does not count, and the headline says so.
    expect(describeDiscoveryTarget({ ...run, eligible_found: 9 }).parts[0]).toContain(
      "Found 9 of 10 requested new companies; 1 left the count during research");
    // Replaced, the target is met; the company is still named, with the reason.
    const replaced = describeDiscoveryTarget({ ...run, outside_after_research: [{ domain: "far.com", reason }] }).parts.join(" ");
    expect(replaced).toContain("(target reached)");
    expect(replaced).toContain(`1 company found by research to be outside the region, not counted and kept for its own region: far.com (${reason})`);
    // A run saved before the names were kept still shows the count.
    expect(describeDiscoveryTarget(run).parts).toContain("7 companies left out before research because of location");
  });

  it("names the companies left out because they do not fit", () => {
    const run = { discovery_target: 2, eligible_found: 2, discovery_stop_reason: "target_reached" as const };
    const reason = "not a technology company (its own site: brewery); no open job could be confirmed";
    const one = describeDiscoveryTarget({ ...run, excluded_before_discovery: { unsuitable: 1 }, left_out_by_fit: [{ domain: "a.com", reason }] });
    expect(one.parts).toContain(`1 company left out before research because CSG could not sell to it: a.com (${reason})`);
    const many = describeDiscoveryTarget({ ...run, excluded_before_discovery: { unsuitable: 6 },
      left_out_by_fit: Array.from({ length: 6 }, (_, i) => ({ domain: `c${i}.com` })) }).parts.join(" ");
    expect(many).toContain("6 companies left out before research because CSG could not sell to them: c0.com");
    expect(many).toContain("; and 1 more");
    expect(many).not.toContain("c5.com");
  });

  it("says how discovery with Serper went, and when Google Search was used", () => {
    const run = { discovery_target: 5, eligible_found: 5, discovery_rounds: 2, discovery_stop_reason: "target_reached" as const };
    expect(describeDiscoveryTarget(run).parts).toHaveLength(1);
    const used = describeDiscoveryTarget({ ...run, discovery_search: {
      provider: "serper_search", names: 40, left_out_it_services: 6, left_out_not_a_company: 1, left_out_closed: 1,
      left_out_no_website: 3, google_asked_because: "serper_refused" } }).parts;
    expect(used).toContain("Serper named 40 companies; left out 6 IT service firms or agencies, 2 that are not operating companies, 3 without a confirmed website");
    expect(used).toContain("Google Search was asked as well: Serper refused the requests (key or credits)");
    const unused = describeDiscoveryTarget({ ...run, discovery_search: { serper_not_used: "no_key" } }).parts;
    expect(unused).toContain("Companies were found with Google Search, not Serper: its key is missing");
  });

  it("names the round limit", () => {
    const { parts } = describeDiscoveryTarget({
      discovery_target: 50, eligible_found: 20, discovery_rounds: 8, discovery_stop_reason: "round_limit",
    });
    expect(parts[0]).toContain("Found 20 of 50 requested new companies; stopped at the search limit after 8 searches (30 short)");
  });

  it("treats a search that stopped on an error as a problem and keeps what was found", () => {
    const result = describeDiscoverResult({
      ...base, discovery_target: 10, eligible_found: 4, discovery_stop_reason: "provider_error",
      discovery_error: "all 2 discovery queries failed",
    });
    expect(result.tone).toBe("error");
    expect(result.message).toContain("Found 4 of 10 requested new companies");
    expect(result.message).toContain("Discovery stopped early: all 2 discovery queries failed");
  });

  it("uses singular wording", () => {
    const { parts } = describeDiscoveryTarget({
      discovery_target: 1, eligible_found: 1, discovery_stop_reason: "target_reached",
    });
    expect(parts[0]).toBe("Found 1 of 1 requested new company (target reached)");
  });

  it("says nothing for older results and for the single-pass fallback", () => {
    expect(describeDiscoveryTarget({ discovered: 5 }).parts).toEqual([]);
    expect(describeDiscoveryTarget({
      discovery_target: 100, eligible_found: 5, discovery_stop_reason: "single_pass",
    }).parts).toEqual([]);
    expect(describeDiscoverResult({ discovered: 5, scored: 5 }).message).not.toContain("requested");
  });
});

describe("run job-discovery statistics", () => {
  const run = {
    region: "GA", discovered: 10, scored: 10, disqualified: 0, hiring_signal_unknown: 6,
    job_discovery_outcomes: { verified_ats: 2, verified_careers_page: 1, incomplete_sources_inaccessible: 5, no_open_jobs_found: 1, failed_technical_error: 1 },
    reqs_fetched: 12, reqs_verified: 7, reqs_unverified: 5,
  };

  it("explains the companies without a confirmed signal by cause, not as 'after ATS, careers-page and web checks'", () => {
    const { message } = describeDiscoverResult(run);
    expect(message).toContain("6 of 10 companies had no confirmed job signal (5 where no open role was confirmed and a source may have been unreadable or a web search not run, 1 where nothing was found, 1 with a technical error)");
    expect(message).toContain("not a confirmed zero");
    expect(message).not.toContain("after ATS, careers-page, and web checks");
  });

  it("shows how job discovery concluded and the unverified leads kept apart from verified roles", () => {
    const { message } = describeDiscoverResult(run);
    expect(message).toContain("Job discovery: 3 with verified open roles (2 via job board, 1 via careers pages)");
    expect(message).toContain("5 incomplete (no open role confirmed; a source may have been unreadable or the web search not run)");
    expect(message).toContain("1 failed with a technical error");
    expect(message).toContain("5 unverified leads kept for reference, not counted");
  });

  it("says nothing about job discovery for a run that recorded no outcomes", () => {
    const { message } = describeDiscoverResult({ region: "GA", discovered: 3, scored: 3, hiring_signal_unknown: 0 });
    expect(message).not.toContain("Job discovery:");
  });

  it("an older run with many unknowns keeps a plain, accurate sentence", () => {
    const { message } = describeDiscoverResult({ region: "GA", discovered: 4, scored: 4, hiring_signal_unknown: 4 });
    expect(message).toContain("4 of 4 companies had no confirmed job signal; this is not a confirmed zero");
  });
});

describe("contact discovery in the run summary", () => {
  it("says what discovery achieved, not just that Hunter answered", () => {
    const result = describeDiscoverResult({
      discovered: 3, scored: 3,
      contacts: { found: 3, contacts_saved: 12, verified: 1, manual_verification: 1, no_suitable: 1 },
    });
    expect(result.message).toContain("12 contact(s) found");
    expect(result.message).toContain("1 with a suitable contact and a confirmed email");
    expect(result.message).toContain("1 with a suitable contact whose email needs manual verification");
    expect(result.message).toContain("1 with no suitable contact");
  });

  it("copes with an older server that does not send the breakdown", () => {
    const result = describeDiscoverResult({ discovered: 1, scored: 1, contacts: { found: 1, contacts_saved: 2 } });
    expect(result.message).toContain("2 contact(s) found");
    expect(result.message).not.toContain("Contact discovery:");
  });
});
