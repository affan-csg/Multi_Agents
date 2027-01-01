import type { RunResult } from "./agents/research";
import { formatCompanyOutcome } from "./discoverOutcome";
import { describeJobDiscoveryRun, describeUnconfirmedCauses } from "./jobDiscovery";

export interface DiscoverResultDescription {
  tone: "success" | "error";
  message: string;
}

const ENRICH_FAILURE_LABEL: Record<string, string> = {
  no_api_key: "no GEMINI_API_KEY configured",
  quota_exhausted: "a provider quota limit was reached",
  rate_limited: "rate limited (429); retries exhausted",
  connection_error: "connection/TLS error reaching the API",
  timeout: "request timed out",
  parse_error: "the provider response could not be parsed",
  request_error: "the provider request failed",
};

const ENRICHMENT_STATUS_LABEL: Record<string, string> = {
  complete: "fully researched",
  complete_with_gaps: "completed with unavailable fields",
  partial: "partially researched",
  research_incomplete: "research incomplete",
  failed: "did not finish",
};

const COMPANY_STATUS_LABEL: Record<string, string> = {
  complete: "fully researched",
  complete_with_gaps: "completed with unavailable fields",
  partial: "partially researched",
  research_incomplete: "research incomplete",
  failed: "did not finish",
};

const OPERATIONAL_ENRICH_FAILURES = new Set([
  "no_api_key", "quota_exhausted", "rate_limited", "connection_error",
  "timeout", "parse_error", "request_error", "interrupted",
]);

const VALIDATION_MARKERS = [
  "supporting url", "conflicting claims", "grounding",
  "could not be verified", "not present in provider", "excerpt",
];

function summaryDetail(item: { missing_fields?: Record<string, string>; review_fields?: Record<string, string>; blocking_fields?: Record<string, string> }): string {
  return Object.values({
    ...(item.missing_fields || {}),
    ...(item.review_fields || {}),
    ...(item.blocking_fields || {}),
  }).join(" ").toLowerCase();
}

/** The research status as shown. A company whose research found values but was
 *  marked for review reads as completed, with whatever is missing unavailable. */
export function presentedEnrichmentStatus(status?: string, failureReason?: string, detail = ""): string {
  if (!status) return "";
  if (status === "needs_review") return "complete_with_gaps";
  if (status === "failed" && failureReason && OPERATIONAL_ENRICH_FAILURES.has(failureReason)) return "failed";
  if (status !== "failed") return status;
  const text = detail.toLowerCase();
  if (VALIDATION_MARKERS.some((marker) => text.includes(marker))) return "complete_with_gaps";
  if (failureReason === "incomplete_result" || failureReason === "partial") return "partial";
  if (failureReason === "needs_review" || failureReason === "complete_with_gaps") return "complete_with_gaps";
  return "research_incomplete";
}

const SERPER_NOT_USED: Record<string, string> = {
  no_key: "its key is missing",
  permission_not_confirmed: "permission to store its results is not recorded",
  unknown_provider: "the setting names an unknown provider",
};

const GOOGLE_ASKED: Record<string, string> = {
  exhausted: "Serper stopped finding new companies",
  round_limit: "Serper reached its search limit",
  no_results: "Serper found no companies",
  serper_refused: "Serper refused the requests (key or credits)",
  serper_unavailable: "Serper did not answer",
  reading_failed: "the Serper results could not be read",
};

/** How a run set to find companies with Serper went: what was filtered out, and when Google Search was used. */
function describeDiscoverySearch(search: NonNullable<RunResult["discovery_search"]>): string[] {
  if (search.serper_not_used) {
    return [`Companies were found with Google Search, not Serper: ${SERPER_NOT_USED[search.serper_not_used] ?? search.serper_not_used}`];
  }
  const out: string[] = [];
  const left: string[] = [];
  if (search.left_out_it_services) left.push(`${search.left_out_it_services} IT service firms or agencies`);
  const noCompany = (search.left_out_not_a_company ?? 0) + (search.left_out_closed ?? 0);
  if (noCompany) left.push(`${noCompany} that are not operating companies`);
  if (search.left_out_no_website) left.push(`${search.left_out_no_website} without a confirmed website`);
  if (search.names) out.push(`Serper named ${plural(search.names, "company", "companies")}${left.length ? `; left out ${left.join(", ")}` : ""}`);
  if (search.google_asked_because) {
    out.push(`Google Search was asked as well: ${GOOGLE_ASKED[search.google_asked_because] ?? search.google_asked_because}`);
  }
  return out;
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** Found-versus-requested for a run, why the search stopped, and what was left
 *  out as already researched. Empty for a run that predates top-up discovery
 *  (no `discovery_target`) or used the single-pass fallback. */
export function describeDiscoveryTarget(run: Partial<RunResult>): { parts: string[]; problems: string[] } {
  const parts: string[] = [];
  const problems: string[] = [];
  const target = run.discovery_target;
  const reason = run.discovery_stop_reason;
  if (typeof target !== "number" || target <= 0 || !reason || reason === "single_pass") {
    return { parts, problems };
  }
  const found = run.eligible_found ?? 0;
  const short = run.discovery_shortfall ?? Math.max(target - found, 0);
  const where = run.region ? ` for ${run.region}` : "";
  const rounds = run.discovery_rounds ?? 0;
  const searches = `${plural(rounds, "search", "searches")}`;
  let headline = `Found ${found} of ${target} requested new ${target === 1 ? "company" : "companies"}`;
  if (short === 0) {
    headline += " (target reached)";
  } else if (reason === "target_reached") {
    // Research placed them outside the region, or found them to be companies already held.
    headline += `; ${short} left the count during research: outside the region, or already known`;
  } else if (reason === "exhausted") {
    headline += `; discovery exhausted${where}: ${searches} in a row stopped finding new eligible companies (${short} short)`;
  } else if (reason === "round_limit") {
    headline += `; stopped at the search limit after ${searches} (${short} short)`;
  } else if (reason === "no_results") {
    headline += "; the search returned no companies";
  } else if (reason === "provider_error") {
    headline += `; the search stopped early (${short} short)`;
    problems.push(`Discovery stopped early${run.discovery_error ? `: ${run.discovery_error}` : "."}`);
  }
  parts.push(headline);
  if (run.discovery_search) parts.push(...describeDiscoverySearch(run.discovery_search));

  const skipped = run.excluded_before_discovery ?? {};
  const state = skipped.researched_in_state ?? 0;
  const sameSearch = skipped.same_search_unlocated ?? 0;
  const region = skipped.researched_in_region ?? 0;
  const sameBatch = skipped.same_company_in_batch ?? 0;
  const settled = skipped.settled ?? 0;
  const outOfRegion = (skipped.out_of_region ?? 0) + (skipped.headquarters_unconfirmed ?? 0);
  const left: string[] = [];
  if (state) left.push(`${state} already researched in this state`);
  if (sameSearch) left.push(`${sameSearch} already found by this region's search with no known state`);
  if (region) left.push(`${region} already researched for this region, wherever their headquarters are`);
  if (sameBatch) left.push(`${sameBatch} that were the same company as another one found in this run`);
  if (settled) left.push(`${settled} already qualified, suppressed or disqualified`);
  if (left.length) parts.push(`Skipped ${left.join(", ")}`);
  if (outOfRegion) {
    const placed = run.left_out_by_location ?? [];
    const named = placed.slice(0, 5).map((c) => (c.reason ? `${c.domain} (${c.reason})` : c.domain)).join("; ");
    const more = named && outOfRegion > 5 ? `; and ${outOfRegion - 5} more` : "";
    parts.push(`${plural(outOfRegion, "company", "companies")} left out before research because of location${named ? `: ${named}${more}` : ""}`);
  }
  const unsuitable = skipped.unsuitable ?? 0;
  if (unsuitable) {
    const named = (run.left_out_by_fit ?? []).slice(0, 5).map((c) => (c.reason ? `${c.domain} (${c.reason})` : c.domain)).join("; ");
    const more = named && unsuitable > 5 ? `; and ${unsuitable - 5} more` : "";
    parts.push(`${plural(unsuitable, "company", "companies")} left out before research because CSG could not sell to ${unsuitable === 1 ? "it" : "them"}${named ? `: ${named}${more}` : ""}`);
  }
  const after = run.outside_after_research ?? [];
  if (after.length) {
    const named = after.slice(0, 5).map((c) => (c.reason ? `${c.domain} (${c.reason})` : c.domain)).join("; ");
    const more = after.length > 5 ? `; and ${after.length - 5} more` : "";
    parts.push(`${plural(after.length, "company", "companies")} found by research to be outside the region, not counted and kept for ${after.length === 1 ? "its" : "their"} own region: ${named}${more}`);
  }
  if (run.unlocated_matches) {
    parts.push(`${plural(run.unlocated_matches, "company", "companies")} matched a stored company with no known state and stayed eligible`);
  }
  return { parts, problems };
}

export function describeDiscoverResult(
  result: RunResult | Record<string, unknown> | null,
): DiscoverResultDescription {
  const run = (result || {}) as Partial<RunResult>;
  const parts: string[] = [];
  const problems: string[] = [];

  const target = describeDiscoveryTarget(run);
  parts.push(...target.parts);
  problems.push(...target.problems);

  if (typeof run.discovered === "number") {
    parts.push(`${run.discovered} compan${run.discovered === 1 ? "y" : "ies"} discovered`);
  }
  if (typeof run.scored === "number") parts.push(`${run.scored} scored`);
  if (run.tiers) {
    const ab = (run.tiers.A ?? 0) + (run.tiers.B ?? 0);
    if (ab > 0) parts.push(`${ab} Tier A/B`);
  }

  const enrichmentSummary = run.enrichment_summary;
  const entries = enrichmentSummary && typeof enrichmentSummary === "object"
    ? Object.entries(enrichmentSummary)
    : [];
  if (entries.length > 0) {
    const counts = new Map<string, number>();
    const presented = entries.map(([domain, item]) => {
      const status = presentedEnrichmentStatus(item.status, item.failure_reason, summaryDetail(item));
      counts.set(status, (counts.get(status) || 0) + 1);
      return [domain, item, status] as const;
    });
    for (const status of ["complete", "partial", "complete_with_gaps", "research_incomplete"] as const) {
      const count = counts.get(status) || 0;
      if (count) parts.push(`${count} ${ENRICHMENT_STATUS_LABEL[status]}`);
    }
    const attention = presented.filter(([, , status]) => status !== "complete" && status !== "failed");
    const details = attention.slice(0, 8).map(([domain, , status]) => (
      `${domain}: ${COMPANY_STATUS_LABEL[status] || status}`
    ));
    if (attention.length > details.length) {
      details.push(`${attention.length - details.length} more company result(s) in run details`);
    }
    if (details.length) parts.push(details.join("; "));
    const failed = presented.filter(([, , status]) => status === "failed");
    if (failed.length > 0) {
      const reasons = failed.map(([domain, item]) => (
        `${domain} (${ENRICH_FAILURE_LABEL[item.failure_reason || ""] || "enrichment did not finish"})`
      ));
      problems.push(`Enrichment did not finish for ${failed.length} compan${failed.length === 1 ? "y" : "ies"}: ${reasons.join(", ")}`);
    }
  } else {
    if (run.enrich_partial) parts.push(`${run.enrich_partial} partially researched`);
    const withGaps = (run.enrich_complete_with_gaps ?? 0) + (run.enrich_needs_review ?? 0);
    if (withGaps) parts.push(`${withGaps} completed with unavailable fields`);
    if (run.enrich_research_incomplete) {
      parts.push(`${run.enrich_research_incomplete} research incomplete`);
    }
  }

  if (entries.length === 0 && run.enrich_failures && typeof run.enrich_failures === "object") {
    const operational: [string, number][] = [];
    let withGaps = 0;
    let partial = 0;
    let incomplete = 0;
    for (const [reason, count] of Object.entries(run.enrich_failures)) {
      if (!count) continue;
      if (OPERATIONAL_ENRICH_FAILURES.has(reason)) operational.push([reason, count]);
      else if (reason === "incomplete_result" || reason === "partial") partial += count;
      else if (reason === "needs_review" || reason === "ungrounded_response") withGaps += count;
      else incomplete += count;
    }
    if (partial) parts.push(`${partial} partially researched`);
    if (withGaps) parts.push(`${withGaps} completed with unavailable fields`);
    if (incomplete) parts.push(`${incomplete} research incomplete`);
    if (operational.length > 0) {
      const total = operational.reduce((sum, [, count]) => sum + count, 0);
      const reasons = operational.map(([reason, count]) => `${ENRICH_FAILURE_LABEL[reason] || "enrichment did not finish"} (${count})`);
      problems.push(`Enrichment did not finish for ${total} compan${total === 1 ? "y" : "ies"}: ${reasons.join(", ")}`);
    }
  }

  const companyOutcomes = Array.isArray(run.company_outcomes) ? run.company_outcomes : [];
  if (companyOutcomes.length > 0) {
    for (const outcome of companyOutcomes.slice(0, 5)) {
      const formatted = formatCompanyOutcome(outcome);
      (formatted.tone === "error" ? problems : parts).push(formatted.message);
    }
    if (companyOutcomes.length > 5) {
      parts.push(`${companyOutcomes.length - 5} more company outcomes in run details`);
    }
  } else if (run.existing_matches?.length) {
    parts.push(`${run.existing_matches.length} existing compan${run.existing_matches.length === 1 ? "y" : "ies"} matched and not reprocessed`);
  } else if (run.scored === 0 && (run.discovered ?? 0) > 0) {
    problems.push("No per-company processing outcomes were returned; inspect the run records for the precise reason.");
  }

  if (typeof run.hiring_signal_unknown === "number" && typeof run.scored === "number" && run.scored > 0) {
    const total = run.scored + (run.disqualified ?? 0);
    if (total > 0 && run.hiring_signal_unknown / total >= 0.5) {
      parts.push(
        `${run.hiring_signal_unknown} of ${total} compan${total === 1 ? "y" : "ies"} had no confirmed job signal` +
          `${describeUnconfirmedCauses(run.job_discovery_outcomes)}; this is not a confirmed zero and does not establish poor company fit.`,
      );
    }
  }
  const jobOutcomes = describeJobDiscoveryRun(run.job_discovery_outcomes, run.reqs_unverified);
  if (jobOutcomes) parts.push(jobOutcomes);

  const qualify = run.qualify as { qualified: number; errors: number; error?: string } | undefined;
  const contacts = run.contacts as {
    found: number; contacts_saved: number; error?: string;
    /** Companies by what discovery actually achieved (a Hunter call that succeeds is not a contact found). */
    verified?: number; manual_verification?: number; no_suitable?: number;
  } | undefined;
  if (qualify && "error" in qualify && qualify.error) {
    problems.push(`Qualify step failed: ${qualify.error}`);
  } else if (qualify?.qualified) {
    parts.push(`${qualify.qualified} qualified`);
    if (qualify.errors) problems.push(`${qualify.errors} qualification lookup(s) failed`);
  }
  if (contacts && "error" in contacts && contacts.error) {
    problems.push(`Contacts step failed: ${contacts.error}`);
  } else if (contacts?.contacts_saved) {
    parts.push(`${contacts.contacts_saved} contact(s) found`);
  }
  if (contacts && !("error" in contacts && contacts.error) && contacts.verified !== undefined) {
    const bits = [
      `${contacts.verified} with a suitable contact and a confirmed email`,
      `${contacts.manual_verification ?? 0} with a suitable contact whose email needs manual verification`,
      `${contacts.no_suitable ?? 0} with no suitable contact`,
    ];
    parts.push(`Contact discovery: ${bits.join(", ")}`);
  }

  const waiting = (run.needs_contact as string[] | undefined) ?? [];
  if (waiting.length) {
    const named = waiting.slice(0, 5).join(", ") + (waiting.length > 5 ? ", …" : "");
    parts.push(`${waiting.length} selected compan${waiting.length === 1 ? "y has" : "ies have"} no contact yet and wait${waiting.length === 1 ? "s" : ""} in Outreach's Manual Review as "Contact needed": ${named}`);
  }

  const selected = (run.advanced_domains ?? []).length;
  if (selected) {
    const counts = run.selected_tier_counts ?? {};
    const byTier = ["A", "B", "C"].filter((t) => counts[t]).map((t) => `${counts[t]} Tier ${t}`).join(" + ");
    parts.push(`${plural(selected, "company", "companies")} selected for Outreach${byTier ? `: ${byTier}` : ""}`);
  }
  const reasons = Object.entries(run.held_for_review ?? {});
  const outside = reasons.filter(([, why]) => why.some((r) => r.code === "out_of_region"));
  if (outside.length) {
    parts.push(`${plural(outside.length, "company", "companies")} scored but not selected because of location: `
      + outside.map(([domain, why]) => `${domain} (${why.find((r) => r.code === "out_of_region")?.detail})`).join("; "));
  }
  const held = reasons.filter((entry) => !outside.includes(entry)).map(([domain]) => domain);
  if (held.length) {
    const named = held.slice(0, 5).join(", ") + (held.length > 5 ? ", …" : "");
    parts.push(`${held.length} left out of qualification: ${named} (reasons on each company page)`);
  }
  const noted = Object.keys((run.advanced_with_notes as Record<string, unknown> | undefined) ?? {});
  if (noted.length) {
    parts.push(`${noted.length} selected company${noted.length === 1 ? "" : "ies"} advanced with review notes (details on each company page)`);
  }
  const beyond = (run.not_advanced_beyond_cap as unknown[] | undefined) ?? [];
  if (beyond.length) {
    parts.push(`${beyond.length} Tier A/B beyond the Top N not advanced (kept in the results)`);
  }
  if (run.lineage_missing) {
    parts.push(`${run.lineage_missing} score(s) saved without a recorded input snapshot; not qualified or handed off`);
  }

  const summary = parts.length ? parts.join(" · ") : "Run completed.";
  return problems.length
    ? { tone: "error", message: `${summary}\n${problems.join("\n")}` }
    : { tone: "success", message: summary };
}