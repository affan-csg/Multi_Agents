import { describe, expect, it } from "vitest";
import type { UsageSummary } from "../../agents/research";
import { usd, num, combineGemini, combineGrounding, mergeBreakdown, retryOverheadPct,
  usageRange, percentChange, periodKey, trend, unitCosts, spendSpike, usageAlerts, withSearches, runLabel,
  combineServices, serviceTrend, logFigures } from "./aiUsage";
import type { GroundingUsage } from "../../agents/research";

function summary(over: Partial<UsageSummary["providers"]["gemini"]> = {},
                 extra: Partial<UsageSummary> = {}): UsageSummary {
  const gemini = {
    requests: 0, successes: 0, failures: 0, retries: 0, rate_limited_429: 0,
    quota_exhausted: 0, connection_errors: 0, parse_errors: 0, other_errors: 0,
    prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, avg_latency_ms: null,
    daily: [], ...over,
  };
  const hunter = { ...gemini, daily: [] };
  return {
    window_hours: null, since: null,
    providers: { gemini, hunter }, ...extra,
  } as UsageSummary;
}

describe("usd formatting", () => {
  it("shows a dash for unavailable, never a fake 0", () => {
    expect(usd(null)).toBe("—");
    expect(usd(undefined)).toBe("—");
  });
  it("keeps 4 dp for sub-cent estimates so a small draft cost does not vanish", () => {
    expect(usd(0.0019)).toBe("$0.0019");
  });
  it("uses cents for larger amounts", () => {
    expect(usd(12.5)).toBe("$12.50");
    expect(usd(0)).toBe("$0.00");
  });
});

describe("num formatting", () => {
  it("dashes a null (unavailable) but renders a real 0", () => {
    expect(num(null)).toBe("—");
    expect(num(0)).toBe("0");
    expect(num(1234)).toBe((1234).toLocaleString());
  });
});

describe("combineGemini", () => {
  it("sums both agents' token and cost totals", () => {
    const r = summary({ requests: 3, total_tokens: 100, thinking_tokens: 10, est_cost_usd: 0.01, retry_attempts: 1 },
                      { dropped_records: 2 });
    const o = summary({ requests: 2, total_tokens: 50, thinking_tokens: 5, est_cost_usd: 0.02, retry_attempts: 0 },
                      { dropped_records: 1 });
    const t = combineGemini(r, o);
    expect(t.requests).toBe(5);
    expect(t.total_tokens).toBe(150);
    expect(t.thinking_tokens).toBe(15);
    expect(t.est_cost_usd).toBeCloseTo(0.03, 9);
    expect(t.retry_attempts).toBe(1);
    expect(t.dropped).toBe(3);
  });
  it("treats a missing agent as zero, never NaN", () => {
    const t = combineGemini(undefined, null);
    expect(t.requests).toBe(0);
    expect(t.est_cost_usd).toBe(0);
    expect(Number.isNaN(t.total_tokens)).toBe(false);
  });
});

describe("combineGrounding", () => {
  // Build a grounding block from a month->requests map (the server fills by_month).
  const g = (byMonth: Record<string, number>, over: Partial<GroundingUsage> = {}): GroundingUsage => {
    const free = over.free_requests_per_month ?? 5000;
    const months = Object.entries(byMonth).map(([month, requests]) => ({
      month, requests, billable: Math.max(requests - free, 0),
    }));
    const requests = months.reduce((t, m) => t + m.requests, 0);
    return {
      requests, free_requests_per_month: free, per_thousand_after: 14,
      months_covered: months.length, free_allowance_total: free * months.length,
      billable_requests: months.reduce((t, m) => t + m.billable, 0),
      est_cost_usd: 0, by_month: months, full_month_window: false, ...over,
    };
  };

  it("applies the free allowance PER MONTH and ONCE across both agents", () => {
    // Nov: R 20,000 + O 20,000 = 40,000; Dec: R 25,880 + O 20,000 = 45,880.
    // Each month 5,000 free (shared across agents) -> 35,000 + 40,880 = 75,880
    // billable @ $14/1k = $1,062.32 (reproduces the real Nov-Dec Vertex bill).
    const r = summary({}, { grounding: g({ "2026-11": 20000, "2026-12": 25880 }) });
    const o = summary({}, { grounding: g({ "2026-11": 20000, "2026-12": 20000 }) });
    const c = combineGrounding(r, o);
    expect(c.priced).toBe(true);
    expect(c.requests).toBe(85880);
    expect(c.months_covered).toBe(2);
    expect(c.free_allowance_total).toBe(10000);  // 5,000 x 2 months
    expect(c.billable_requests).toBe(75880);
    expect(c.after_allowance_usd).toBeCloseTo(1062.32, 2);
    expect(c.est_cost_usd).toBeCloseTo(1202.32, 2);    // all 85,880 at list price
  });

  it("does NOT double-count the free tier across agents in the same month", () => {
    // Both agents 3,000 in Dec = 6,000 combined; one 5,000 allowance -> 1,000
    // billable -> $14. Applying 5,000 per agent would wrongly give $0.
    const r = summary({}, { grounding: g({ "2026-12": 3000 }) });
    const o = summary({}, { grounding: g({ "2026-12": 3000 }) });
    const c = combineGrounding(r, o);
    expect(c.billable_requests).toBe(1000);
    expect(c.after_allowance_usd).toBeCloseTo(14, 6);
    expect(c.est_cost_usd).toBeCloseTo(84, 6);
  });

  it("frees the allowance again each additional month", () => {
    const oneMonth = combineGrounding(summary({}, { grounding: g({ "2026-12": 16000 }) }), summary());
    const twoMonths = combineGrounding(
      summary({}, { grounding: g({ "2026-11": 8000, "2026-12": 8000 }) }), summary());
    expect(oneMonth.after_allowance_usd).toBeCloseTo(154, 6);   // (16,000-5,000)*14/1k
    expect(twoMonths.after_allowance_usd).toBeCloseTo(84, 6);    // 2 x (8,000-5,000)*14/1k
  });

  it("shows no allowance figure for one run (the server sends no free queries)", () => {
    const run = g({ "2026-12": 928 }, { free_requests_per_month: 0 });
    const c = combineGrounding(summary({}, { grounding: run }), summary());
    expect(c.est_cost_usd).toBeCloseTo(12.992, 3);
    expect(c.after_allowance_usd).toBeNull();
  });

  it("reports priced=false and no cost when neither agent has a grounding block", () => {
    const c = combineGrounding(summary(), summary());
    expect(c.priced).toBe(false);
    expect(c.est_cost_usd).toBe(0);
  });

  it("works with grounding present on only one agent", () => {
    const r = summary({}, { grounding: g({ "2026-12": 12000 }) });
    const c = combineGrounding(r, summary());
    expect(c.priced).toBe(true);
    expect(c.billable_requests).toBe(7000);              // 12,000 - 5,000
    expect(c.after_allowance_usd).toBeCloseTo(98, 6);
  });
});

describe("mergeBreakdown", () => {
  const row = (group: string, cost: number, requests = 1) => ({
    group, requests, failures: 0, retry_attempts: 0, prompt_tokens: 0, completion_tokens: 0,
    thinking_tokens: 0, cached_tokens: 0, tool_tokens: 0, total_tokens: 0, grounding_requests: 0,
    est_cost_usd: cost,
  });
  it("sums same-group rows across agents and sorts by cost desc", () => {
    const r = summary({}, { breakdown: [row("qualify", 0.01), row("enrich", 0.002)] });
    const o = summary({}, { breakdown: [row("qualify", 0.005), row("drafting", 0.02)] });
    const merged = mergeBreakdown(r, o);
    expect(merged[0].group).toBe("drafting");           // 0.02, most expensive first
    const qualify = merged.find((m) => m.group === "qualify")!;
    expect(qualify.est_cost_usd).toBeCloseTo(0.015, 9);  // summed across agents
    expect(qualify.requests).toBe(2);
  });
  it("is empty when neither agent has a breakdown", () => {
    expect(mergeBreakdown(summary(), summary())).toEqual([]);
  });
});

describe("retryOverheadPct", () => {
  it("is 0 when there are no requests (never divides by zero)", () => {
    expect(retryOverheadPct(combineGemini(summary(), summary()))).toBe(0);
  });
  it("is the whole-number percentage of attempts that were retries", () => {
    const t = combineGemini(summary({ requests: 10, retry_attempts: 3 }), undefined);
    expect(retryOverheadPct(t)).toBe(30);
  });
});

describe("usageRange", () => {
  const now = Date.parse("2026-12-28T12:34:00Z");
  it("gives the last 7 days and the 7 before, from a whole hour", () => {
    expect(usageRange("7d", { now })).toEqual({
      since: "2026-12-21T12:00:00.000Z", until: undefined,
      previous: { since: "2026-12-14T12:00:00.000Z", until: "2026-12-21T12:00:00.000Z" },
    });
  });
  it("includes both ends of a custom range of local days", () => {
    const local = (month: number, day: number) => new Date(2026, month - 1, day).toISOString();
    expect(usageRange("custom", { from: "2026-12-01", to: "2026-12-02" })).toEqual({
      since: local(12, 1), until: local(12, 3),
      previous: { since: local(11, 29), until: local(12, 1) },
    });
  });
  it("offers no comparison for an open or unbounded range", () => {
    expect(usageRange("all")).toEqual({});
    expect(usageRange("custom", { from: "2026-12-01" }).previous).toBeUndefined();
    expect(usageRange("latest_run", { latestRunStart: "2026-12-28T00:00:00Z" }).previous).toBeUndefined();
  });
});

describe("trends and comparison", () => {
  const day = (date: string, est_cost_usd: number, grounding_requests = 0) =>
    ({ date, requests: 1, failures: 0, total_tokens: 0, est_cost_usd, grounding_requests });
  const grounding: GroundingUsage = {
    requests: 0, free_requests_per_month: 5000, per_thousand_after: 14, months_covered: 1,
    free_allowance_total: 5000, billable_requests: 0, est_cost_usd: 0, by_month: [], full_month_window: false,
  };
  it("starts a week on Monday and groups months", () => {
    expect(periodKey("2026-12-27", "week")).toBe("2026-12-21");   // a Sunday
    expect(periodKey("2026-12-28", "week")).toBe("2026-12-28");
    expect(periodKey("2026-12-28", "month")).toBe("2026-12");
  });
  it("adds searches at list price to each period", () => {
    const research = summary({ daily: [day("2026-12-21", 1, 100), day("2026-12-22", 1)] }, { grounding });
    const [week] = trend(research, null, "week");
    expect(week.research).toBeCloseTo(3.4);
    expect(week.searches).toBe(100);
  });
  it("has no percentage against nothing", () => {
    expect(percentChange(5, 0)).toBeNull();
    expect(percentChange(50, 100)).toBe(-50);
  });
  it("reports a spike only when the latest day is far above the others", () => {
    const flat = [1, 2, 3, 4].map((n) => ({ date: `2026-12-0${n}`, research: 1, outreach: 0, searches: 0 }));
    expect(spendSpike(flat)).toBeNull();
    expect(spendSpike([...flat, { date: "2026-12-05", research: 9, outreach: 0, searches: 0 }])).toContain("$9.00");
  });
  it("names which agent an alert came from", () => {
    const research = summary({}, { alerts: [{ kind: "failures", message: "9 of 20 requests failed." }] });
    expect(usageAlerts(research, null)).toEqual(["Research: 9 of 20 requests failed."]);
  });
});

describe("unitCosts", () => {
  const units = (over: Record<string, number>) => ({
    total_usd: 0, drafting_usd: 0, researched_companies: 0, qualified_prospects: 0, drafts: 0, ...over });
  it("divides research spend by companies and drafting spend by drafts", () => {
    const got = unitCosts(
      summary({}, { units: units({ total_usd: 4, researched_companies: 4, qualified_prospects: 2 }) }),
      summary({}, { units: units({ total_usd: 1, drafting_usd: 0.5, drafts: 5 }) }));
    expect([got.perCompany, got.perQualified, got.perDraft, got.totalUsd]).toEqual([1, 2, 0.1, 5]);
  });
  it("shows nothing, never zero, when nothing was produced", () => {
    expect(unitCosts(summary({}, { units: units({ total_usd: 3 }) }), null).perCompany).toBeNull();
  });
});

describe("one selected run", () => {
  const block = {
    requests: 928, free_requests_per_month: 0, per_thousand_after: 14, months_covered: 1,
    free_allowance_total: 0, billable_requests: 928, est_cost_usd: 12.992, full_month_window: false,
    by_month: [{ month: "2026-12", requests: 928, billable: 928 }],
  } as GroundingUsage;

  it("prices its searches at list and raises no free-allowance alert", () => {
    const research = summary({}, { grounding: block });
    expect(combineGrounding(research, undefined)).toMatchObject({ after_allowance_usd: null, est_cost_usd: 12.992 });
    expect(usageAlerts(research, undefined)).toEqual([]);
  });

  it("adds searches to a row's token cost", () => {
    expect(withSearches({ est_cost_usd: 3.9, grounding_requests: 606 }, 14)).toBeCloseTo(12.384, 6);
    expect(withSearches({ est_cost_usd: null }, 14)).toBe(0);
  });

  it("names a run with the local day the date filters use", () => {
    const started = new Date(2026, 11, 28, 23, 30).toISOString();
    expect(runLabel({ run_id: "disc-1", label: "GA Outreach 29 Dec", started_at: started }))
      .toBe("GA Outreach 29 Dec · 2026-12-28");
    expect(runLabel({ run_id: "disc-1" })).toBe("disc-1");
  });
});

describe("four services", () => {
  const block = (over = {}) => ({ requests: 0, failures: 0, retry_attempts: 0, searches: 0, prompt_tokens: 0,
    completion_tokens: 0, thinking_tokens: 0, cached_tokens: 0, tool_tokens: 0, total_tokens: 0, cost_usd: 0, ...over });
  const day = (date: string, est_cost_usd: number, requests = 1, failures = 0, grounding_requests = 0) =>
    ({ date, requests, failures, total_tokens: 0, est_cost_usd, grounding_requests });
  const withProviders = (): UsageSummary => {
    const s = summary({ daily: [day("2026-12-30", 1, 1, 0, 100)] }, {
      grounding: { requests: 100, free_requests_per_month: 5000, per_thousand_after: 14, months_covered: 1,
        free_allowance_total: 5000, billable_requests: 0, est_cost_usd: 1.4, by_month: [], full_month_window: false },
      services: { gemini: block({ requests: 4, retry_attempts: 1, cost_usd: 1 }),
        google_search: block({ requests: 2, searches: 100, cost_usd: 1.4 }),
        exa: block({ requests: 3, failures: 1, searches: 2, cost_usd: 0.014 }),
        serper: block({ requests: 16, searches: 16, cost_usd: 0.016 }),
        total: block({ requests: 23, failures: 1, retry_attempts: 1, searches: 118, cost_usd: 2.43 }) },
    });
    s.providers.exa = { ...s.providers.hunter, daily: [day("2026-12-30", 0.014, 3, 1)] };
    s.providers.serper = { ...s.providers.hunter, daily: [day("2026-12-31", 0.016, 16)] };
    return s;
  };

  it("adds both agents and keeps each request in the total once", () => {
    const outreach = summary({}, { services: { gemini: block({ requests: 2, cost_usd: 0.5 }), google_search: block(),
      exa: block(), serper: block(), total: block({ requests: 2, cost_usd: 0.5 }) } });
    const s = combineServices(withProviders(), outreach);
    expect([s.gemini.requests, s.exa.searches, s.serper.searches, s.google_search.searches]).toEqual([6, 2, 16, 100]);
    expect([s.total.requests, s.total.searches, s.total.retry_attempts]).toEqual([25, 118, 1]);
    expect(s.total.cost_usd).toBeCloseTo(2.93, 6);
    expect(s.gemini.cost_usd + s.google_search.cost_usd + s.exa.cost_usd + s.serper.cost_usd).toBeCloseTo(2.93, 6);
  });
  it("reads a server that does not send services yet", () => {
    const old = summary({ requests: 5, est_cost_usd: 2, grounding_requests: 100, prompt_tokens: 7 },
      { grounding: withProviders().grounding });
    const s = combineServices(old, null);
    expect([s.total.requests, s.total.prompt_tokens, s.google_search.searches]).toEqual([5, 7, 100]);
    expect(s.total.cost_usd).toBeCloseTo(3.4, 6);
  });
  it("draws the same money by service and by agent", () => {
    const by = serviceTrend(withProviders(), null, "day");
    expect(by).toEqual([
      { date: "2026-12-30", gemini: 1, google_search: expect.closeTo(1.4, 9), exa: 0.014, serper: 0 },
      { date: "2026-12-31", gemini: 0, google_search: 0, exa: 0, serper: 0.016 }]);
    const agents = trend(withProviders(), null, "day");
    expect(agents.map((p) => p.research)).toEqual([expect.closeTo(2.414, 6), expect.closeTo(0.016, 6)]);
    expect(agents.map((p) => p.searches)).toEqual([102, 16]);
  });
  it("never shows a search price as a token cost", () => {
    const row = { provider: "exa", success: true, grounding_requests: null, est_cost_usd: 0.007 };
    expect(logFigures(row)).toEqual({ searches: 1, tokenCost: null });
    expect(logFigures({ ...row, success: false, est_cost_usd: null }).searches).toBe(0);
    expect(logFigures({ ...row, provider: "gemini", grounding_requests: 3 })).toEqual({ searches: 3, tokenCost: 0.007 });
    expect(withSearches(row, 14)).toBe(0.007);
  });
  it("adds Exa and Serper to a group's total and merges them across agents", () => {
    const row = { group: "acme.com", requests: 1, failures: 0, retry_attempts: 0, prompt_tokens: 0, completion_tokens: 0,
      thinking_tokens: 0, cached_tokens: 0, tool_tokens: 0, total_tokens: 0, grounding_requests: 10, est_cost_usd: 0.1,
      exa_searches: 3, exa_cost_usd: 0.021, serper_searches: 16, serper_cost_usd: 0.016 };
    const old = { ...row, exa_searches: undefined, exa_cost_usd: undefined, serper_searches: undefined, serper_cost_usd: undefined };
    const [merged] = mergeBreakdown(summary({}, { breakdown: [row] }), summary({}, { breakdown: [old] }));
    expect([merged.exa_searches, merged.serper_searches, merged.grounding_requests]).toEqual([3, 16, 20]);
    expect(withSearches(merged, 14)).toBeCloseTo(0.2 + 0.28 + 0.037, 6);
  });
  it("divides what research runs spent by the runs", () => {
    const units = { total_usd: 10, drafting_usd: 0, researched_companies: 80, qualified_prospects: 0, drafts: 0 };
    expect(unitCosts(summary({}, { units: { ...units, research_runs: 2, run_usd: 9 } }), null).perRun).toBe(4.5);
    expect(unitCosts(summary({}, { units }), null).perRun).toBeNull();
  });
});
