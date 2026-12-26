/** Pure helpers for the AI Usage & Token Monitoring panel (AiUsageTab).
 *  Kept out of the component so they can be unit-tested directly, the same way
 *  addProspects.ts is. No React, no network. */

import type { UsageSummary, UsageBreakdownRow, GroundingUsage } from "../../agents/research";

/** Format a dollar ESTIMATE. Small non-zero amounts keep 4 dp so a $0.0019 draft
 *  does not collapse to "$0.00"; larger amounts use cents. */
export function usd(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n === 0) return "$0.00";
  return n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

export function num(n: number | null | undefined): string {
  return n == null ? "—" : n.toLocaleString();
}

export interface CombinedTotals {
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  thinking_tokens: number;
  cached_tokens: number;
  total_tokens: number;
  grounding_requests: number;
  est_cost_usd: number;
  failures: number;
  retry_attempts: number;
  dropped: number;
}

/** Sum the two agents' Gemini summaries into one set of totals. Missing values
 *  count as 0 for the sum; a NULL field is never invented. */
export function combineGemini(
  research?: UsageSummary | null,
  outreach?: UsageSummary | null,
): CombinedTotals {
  const r = research?.providers?.gemini;
  const o = outreach?.providers?.gemini;
  const s = (a?: number, b?: number) => (a ?? 0) + (b ?? 0);
  return {
    requests: s(r?.requests, o?.requests),
    prompt_tokens: s(r?.prompt_tokens, o?.prompt_tokens),
    completion_tokens: s(r?.completion_tokens, o?.completion_tokens),
    thinking_tokens: s(r?.thinking_tokens, o?.thinking_tokens),
    cached_tokens: s(r?.cached_tokens, o?.cached_tokens),
    total_tokens: s(r?.total_tokens, o?.total_tokens),
    grounding_requests: s(r?.grounding_requests, o?.grounding_requests),
    est_cost_usd: s(r?.est_cost_usd, o?.est_cost_usd),
    failures: s(r?.failures, o?.failures),
    retry_attempts: s(r?.retry_attempts, o?.retry_attempts),
    dropped: s(research?.dropped_records, outreach?.dropped_records),
  };
}

/** Merge both agents' breakdown rows for a dimension into one set, summed by
 *  group and sorted by estimated cost (most expensive first). */
export function mergeBreakdown(
  research?: UsageSummary | null,
  outreach?: UsageSummary | null,
): UsageBreakdownRow[] {
  const map = new Map<string, UsageBreakdownRow>();
  for (const data of [research, outreach]) {
    for (const row of data?.breakdown ?? []) {
      const ex = map.get(row.group);
      if (!ex) {
        map.set(row.group, { ...row });
      } else {
        ex.requests += row.requests;
        ex.failures += row.failures;
        ex.retry_attempts += row.retry_attempts;
        ex.prompt_tokens += row.prompt_tokens;
        ex.completion_tokens += row.completion_tokens;
        ex.thinking_tokens += row.thinking_tokens;
        ex.cached_tokens += row.cached_tokens;
        ex.tool_tokens += row.tool_tokens;
        ex.total_tokens += row.total_tokens;
        ex.grounding_requests += row.grounding_requests;
        ex.est_cost_usd += row.est_cost_usd;
      }
    }
  }
  return Array.from(map.values()).sort((a, b) => b.est_cost_usd - a.est_cost_usd);
}

/** Retry/repair overhead as a whole-number percentage of all attempts. */
export function retryOverheadPct(totals: CombinedTotals): number {
  return totals.requests > 0 ? Math.round((totals.retry_attempts / totals.requests) * 100) : 0;
}

export interface CombinedGrounding {
  requests: number;
  free_requests_per_month: number;   // per-month allowance
  per_thousand_after: number;
  months_covered: number;
  free_allowance_total: number;
  billable_requests: number;
  est_cost_usd: number;
  full_month_window: boolean;
  /** True when a grounding price list was present on at least one agent, so the
   *  estimate is meaningful (vs. no grounding pricing configured at all). */
  priced: boolean;
}

/** Combine both agents' grounding into one estimate, applying the free monthly
 *  allowance PER CALENDAR MONTH and ONCE across both agents. Both agents share
 *  one account allowance, so their per-month request counts are summed before
 *  the allowance is subtracted (applying it per agent would double-count the
 *  free tier). Cost is then summed month-by-month, so a multi-month window frees
 *  the allowance once per month. Returns priced=false when neither agent
 *  reported a grounding price block. */
export function combineGrounding(
  research?: UsageSummary | null,
  outreach?: UsageSummary | null,
): CombinedGrounding {
  const blocks = [research?.grounding, outreach?.grounding].filter(
    (g): g is GroundingUsage => g != null);
  if (blocks.length === 0) {
    return {
      requests: 0, free_requests_per_month: 0, per_thousand_after: 0,
      months_covered: 0, free_allowance_total: 0, billable_requests: 0,
      est_cost_usd: 0, full_month_window: false, priced: false,
    };
  }
  // Shared account allowance/rate: both agents read the same pricing.yaml.
  const free = Math.max(...blocks.map((g) => g.free_requests_per_month ?? 0));
  const rate = Math.max(...blocks.map((g) => g.per_thousand_after ?? 0));
  // Sum each month's requests across both agents, then apply the allowance once
  // per month across the combined count.
  const perMonth = new Map<string, number>();
  for (const g of blocks) {
    for (const m of g.by_month ?? []) {
      perMonth.set(m.month, (perMonth.get(m.month) ?? 0) + (m.requests ?? 0));
    }
  }
  let billable = 0;
  let cost = 0;
  for (const count of perMonth.values()) {
    const b = Math.max(count - free, 0);
    billable += b;
    cost += (b / 1000) * rate;
  }
  const requests = blocks.reduce((t, g) => t + (g.requests ?? 0), 0);
  return {
    requests,
    free_requests_per_month: free,
    per_thousand_after: rate,
    months_covered: perMonth.size,
    free_allowance_total: free * perMonth.size,
    billable_requests: billable,
    est_cost_usd: Math.round(cost * 1e6) / 1e6,
    full_month_window: blocks.every((g) => g.full_month_window),
    priced: true,
  };
}
