/** Pure helpers for the AI Usage & Token Monitoring panel (AiUsageTab).
 *  Kept out of the component so they can be unit-tested directly, the same way
 *  addProspects.ts is. No React, no network. */

import type {
  UsageSummary, UsageBreakdownRow, GroundingUsage, UsageLogRow, UsageService, UsageServiceKey,
} from "../../agents/research";

/** The services that cost money per request, in a fixed order with a fixed colour each (checked for colour
 *  blindness; the same figures are always in a table beside the chart). */
export const SERVICES: { key: UsageServiceKey; label: string; color: string }[] = [
  { key: "gemini", label: "Gemini", color: "#5145e8" },
  { key: "google_search", label: "Google Search", color: "#1baf7a" },
  { key: "exa", label: "Exa", color: "#eda100" },
  { key: "serper", label: "Serper", color: "#e87ba4" },
];
export const serviceLabel = (key: string): string => SERVICES.find((s) => s.key === key)?.label ?? key;
const isSearchProvider = (provider?: string | null) => provider === "exa" || provider === "serper";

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
        for (const f of ["exa_searches", "exa_cost_usd", "serper_searches", "serper_cost_usd"] as const) {
          ex[f] = (ex[f] ?? 0) + (row[f] ?? 0);
        }
      }
    }
  }
  return Array.from(map.values()).sort((a, b) => b.est_cost_usd - a.est_cost_usd);
}

/** A row's token cost plus its searches (Google, Exa, Serper) at list price. */
export function withSearches(
  row: { est_cost_usd?: number | null; grounding_requests?: number | null;
         exa_cost_usd?: number; serper_cost_usd?: number }, perThousand: number,
): number {
  return (row.est_cost_usd ?? 0) + (row.grounding_requests ?? 0) * (perThousand / 1000)
    + (row.exa_cost_usd ?? 0) + (row.serper_cost_usd ?? 0);
}

/** A logged request's searches and token cost. An Exa or Serper request is one search, its price is not a
 *  token cost, and one that failed found nothing. */
export function logFigures(
  row: Pick<UsageLogRow, "provider" | "success" | "grounding_requests" | "est_cost_usd">,
): { searches: number | null; tokenCost: number | null } {
  return isSearchProvider(row.provider)
    ? { searches: row.success ? 1 : 0, tokenCost: null }
    : { searches: row.grounding_requests, tokenCost: row.est_cost_usd };
}

const NO_USAGE: UsageService = {
  requests: 0, failures: 0, retry_attempts: 0, searches: 0, prompt_tokens: 0, completion_tokens: 0,
  thinking_tokens: 0, cached_tokens: 0, tool_tokens: 0, total_tokens: 0, cost_usd: 0,
};

/** A server from before Exa and Serper were counted sends no `services`: read them from its Gemini summary. */
function servicesOf(data?: UsageSummary | null): Partial<Record<UsageServiceKey | "total", Partial<UsageService>>> {
  const g = data?.providers?.gemini;
  if (data?.services || !g) return data?.services ?? {};
  const gemini = { ...g, searches: 0, cost_usd: g.est_cost_usd ?? 0 };
  const google = { searches: g.grounding_requests ?? 0, cost_usd: data?.grounding?.est_cost_usd ?? 0 };
  return { gemini, google_search: google,
           total: { ...gemini, searches: google.searches, cost_usd: gemini.cost_usd + google.cost_usd } };
}

/** Both agents' use of each service, and of all of them together (each request counted once). */
export function combineServices(
  research?: UsageSummary | null, outreach?: UsageSummary | null,
): Record<UsageServiceKey | "total", UsageService> {
  const add = (key: UsageServiceKey | "total") => {
    const sum = { ...NO_USAGE };
    for (const data of [research, outreach]) {
      const block = servicesOf(data)[key];
      if (!block) continue;
      for (const f of Object.keys(NO_USAGE) as (keyof UsageService)[]) sum[f] += block[f] ?? 0;
    }
    return sum;
  };
  return { gemini: add("gemini"), google_search: add("google_search"), exa: add("exa"), serper: add("serper"),
           total: add("total") };
}

/** The viewer's calendar day (YYYY-MM-DD) of a stored UTC time. */
export function localDay(time: string | null | undefined): string {
  const at = new Date(time ?? "");
  if (Number.isNaN(at.getTime())) return "";
  const two = (n: number) => String(n).padStart(2, "0");
  return `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;
}

/** "GA Outreach 29 Dec · 2026-12-29": the date is the local day the date filters use. */
export function runLabel(run: { run_id: string; label?: string | null; started_at?: string | null }): string {
  const day = localDay(run.started_at);
  return `${run.label || run.run_id}${day ? ` · ${day}` : ""}`;
}

/** Retry/repair overhead as a whole-number percentage of all attempts. */
export function retryOverheadPct(totals: { requests: number; retry_attempts: number }): number {
  return totals.requests > 0 ? Math.round((totals.retry_attempts / totals.requests) * 100) : 0;
}

export interface CombinedGrounding {
  requests: number;
  free_requests_per_month: number;   // per-month allowance
  per_thousand_after: number;
  months_covered: number;
  free_allowance_total: number;
  billable_requests: number;
  /** Every search at list price. */
  est_cost_usd: number;
  /** The same if the whole monthly allowance were still free; null for one run. Not the bill. */
  after_allowance_usd: number | null;
  full_month_window: boolean;
  /** True when a grounding price list was present on at least one agent, so the
   *  estimate is meaningful (vs. no grounding pricing configured at all). */
  priced: boolean;
}

/** Combine both agents' grounding: every search at list price, and beside it the
 *  cost if the whole free monthly allowance were left, applying that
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
      est_cost_usd: 0, after_allowance_usd: null, full_month_window: false, priced: false,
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
    est_cost_usd: Math.round((requests / 1000) * rate * 1e6) / 1e6,
    after_allowance_usd: free > 0 ? Math.round(cost * 1e6) / 1e6 : null,
    full_month_window: blocks.every((g) => g.full_month_window),
    priced: true,
  };
}

/** Both agents' requests from before cost monitoring, so the panel can say what its totals rest on. */
export function combineHistory(research?: UsageSummary | null, outreach?: UsageSummary | null) {
  const found = [research?.history, outreach?.history];
  return {
    estimated: found.reduce((n, h) => n + (h?.estimated_requests ?? 0), 0),
    estimatedUsd: found.reduce((n, h) => n + (h?.estimated_usd ?? 0), 0),
    unpriced: found.reduce((n, h) => n + (h?.unpriced_requests ?? 0), 0),
    until: found.map((h) => h?.until ?? "").sort().pop() || null,
  };
}

// --- date ranges and period comparison -------------------------------------

export type UsageWindow = "latest_run" | "7d" | "30d" | "all" | "custom";

export interface UsageRange {
  since?: string;
  until?: string;
  /** The period of the same length just before, when the range has a length. */
  previous?: { since: string; until: string };
}

const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const iso = (ms: number) => new Date(ms).toISOString();

/** Picked dates are the viewer's local days. "Now" is rounded down to the hour so a re-render asks for the same range. */
export function usageRange(
  window: UsageWindow,
  { from, to, latestRunStart, now = Date.now() }:
    { from?: string; to?: string; latestRunStart?: string; now?: number } = {},
): UsageRange {
  const spanning = (since: number, length: number, until?: number): UsageRange => ({
    since: iso(since),
    until: until === undefined ? undefined : iso(until),
    previous: { since: iso(since - length), until: iso(since) },
  });
  if (window === "7d" || window === "30d") {
    const length = (window === "7d" ? 7 : 30) * DAY;
    return spanning(Math.floor(now / HOUR) * HOUR - length, length);
  }
  if (window === "latest_run") return latestRunStart ? { since: latestRunStart } : {};
  if (window === "custom") {
    const start = from ? Date.parse(`${from}T00:00:00`) : NaN;
    const end = to ? Date.parse(`${to}T00:00:00`) + DAY : NaN;
    if (!Number.isNaN(start) && !Number.isNaN(end) && end > start) return spanning(start, end - start, end);
    return {
      since: Number.isNaN(start) ? undefined : iso(start),
      until: Number.isNaN(end) ? undefined : iso(end),
    };
  }
  return {};
}

/** Change from the previous period, or null when there is nothing to compare with. */
export function percentChange(current: number, previous: number): number | null {
  return previous > 0 ? Math.round(((current - previous) / previous) * 100) : null;
}

// --- trends ----------------------------------------------------------------

export type Granularity = "day" | "week" | "month";

export interface TrendPoint { date: string; research: number; outreach: number; searches: number }

/** The Monday (UTC) of a day's week, or its month. */
export function periodKey(date: string, by: Granularity): string {
  if (by === "month") return date.slice(0, 7);
  if (by === "day") return date;
  const day = new Date(`${date}T00:00:00Z`);
  return iso(day.getTime() - ((day.getUTCDay() + 6) % 7) * DAY).slice(0, 10);
}

/** Every day's cost of each service for one agent: what the two trends below add up. */
function dailyCosts(data: UsageSummary | null | undefined, perQuery: number) {
  const days: ({ date: string; searches: number } & Record<UsageServiceKey, number>)[] = [];
  for (const b of data?.providers?.gemini?.daily ?? []) {
    const searches = b.grounding_requests ?? 0;
    days.push({ date: b.date, searches, gemini: b.est_cost_usd ?? 0, google_search: searches * perQuery, exa: 0, serper: 0 });
  }
  for (const key of ["exa", "serper"] as const) {
    for (const b of data?.providers?.[key]?.daily ?? []) {
      days.push({ date: b.date, searches: b.requests - b.failures, gemini: 0, google_search: 0, exa: 0, serper: 0,
                  [key]: b.est_cost_usd ?? 0 });
    }
  }
  return days;
}

export type ServicePoint = { date: string } & Record<UsageServiceKey, number>;

/** Estimated cost per period and service, both agents together. */
export function serviceTrend(
  research: UsageSummary | null | undefined, outreach: UsageSummary | null | undefined, by: Granularity,
): ServicePoint[] {
  const perQuery = combineGrounding(research, outreach).per_thousand_after / 1000;
  const points = new Map<string, ServicePoint>();
  for (const day of [...dailyCosts(research, perQuery), ...dailyCosts(outreach, perQuery)]) {
    const date = periodKey(day.date, by);
    const point = points.get(date) ?? { date, gemini: 0, google_search: 0, exa: 0, serper: 0 };
    for (const { key } of SERVICES) point[key] += day[key];
    points.set(date, point);
  }
  return Array.from(points.values()).sort((a, b) => a.date.localeCompare(b.date));
}

/** Estimated cost per period and agent: tokens plus searches at list price. */
export function trend(
  research: UsageSummary | null | undefined,
  outreach: UsageSummary | null | undefined,
  by: Granularity,
): TrendPoint[] {
  const perQuery = combineGrounding(research, outreach).per_thousand_after / 1000;
  const points = new Map<string, TrendPoint>();
  for (const [agent, data] of [["research", research], ["outreach", outreach]] as const) {
    for (const day of dailyCosts(data, perQuery)) {
      const date = periodKey(day.date, by);
      const point = points.get(date) ?? { date, research: 0, outreach: 0, searches: 0 };
      point[agent] += day.gemini + day.google_search + day.exa + day.serper;
      point.searches += day.searches;
      points.set(date, point);
    }
  }
  return Array.from(points.values()).sort((a, b) => a.date.localeCompare(b.date));
}

// --- unit costs and alerts -------------------------------------------------

export interface UnitCosts {
  totalUsd: number;
  companies: number;
  qualified: number;
  drafts: number;
  perCompany: number | null;
  perQualified: number | null;
  perDraft: number | null;
  runs: number;
  perRun: number | null;
}

/** Companies and qualified prospects come from Research, drafts from Outreach. */
export function unitCosts(research?: UsageSummary | null, outreach?: UsageSummary | null): UnitCosts {
  const r = research?.units;
  const o = outreach?.units;
  const per = (usd_: number | undefined, count: number | undefined) =>
    usd_ !== undefined && count ? usd_ / count : null;
  return {
    totalUsd: (r?.total_usd ?? 0) + (o?.total_usd ?? 0),
    companies: r?.researched_companies ?? 0,
    qualified: r?.qualified_prospects ?? 0,
    drafts: o?.drafts ?? 0,
    perCompany: per(r?.measured_usd ?? r?.total_usd, r?.researched_companies),
    perQualified: per(r?.measured_usd ?? r?.total_usd, r?.qualified_prospects),
    perDraft: per(o?.measured_drafting_usd ?? o?.drafting_usd, o?.drafts),
    runs: r?.research_runs ?? 0,
    perRun: per(r?.run_usd, r?.research_runs),
  };
}

/** A latest day far above the other days of the range. Information only. */
export function spendSpike(daily: TrendPoint[]): string | null {
  if (daily.length < 4) return null;
  const total = (p: TrendPoint) => p.research + p.outreach;
  const latest = daily[daily.length - 1];
  const usual = daily.slice(0, -1).reduce((sum, p) => sum + total(p), 0) / (daily.length - 1);
  return total(latest) > Math.max(1, 3 * usual)
    ? `Spend on ${latest.date} was ${usd(total(latest))}, against ${usd(usual)} on a usual day.`
    : null;
}

export function usageAlerts(research?: UsageSummary | null, outreach?: UsageSummary | null): string[] {
  const found: string[] = [];
  const spike = spendSpike(trend(research, outreach, "day"));
  if (spike) found.push(spike);
  const grounding = combineGrounding(research, outreach);
  if (grounding.billable_requests > 0 && grounding.after_allowance_usd !== null) {
    found.push(`${num(grounding.billable_requests)} Google searches in this range are beyond one free monthly allowance.`);
  }
  for (const [name, data] of [["Research", research], ["Outreach", outreach]] as const) {
    for (const alert of data?.alerts ?? []) found.push(`${name}: ${alert.message}`);
  }
  return found;
}
