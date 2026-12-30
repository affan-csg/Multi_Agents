import type { AdvanceOverview, AdvancePlan } from "./agents/research";

/** Offered for a run with something to select, or with a selection whose steps may be unfinished. */
export function showContinue(run: AdvanceOverview): boolean {
  return run.recorded ? run.selected > 0 : run.available.A + run.available.B + run.available.C > 0;
}

/** Why the run's tier counts are higher than its selection: the companies left out for where they are. */
export function outsideNotice(run: AdvanceOverview): string | null {
  const out = run.outside_region ?? [];
  if (out.length === 0) return null;
  return `${out.length} Tier A/B/C ${out.length === 1 ? "company was" : "companies were"} scored but cannot be selected in this run: `
    + `${out.map((c) => `${c.domain} (${c.reason})`).join("; ")}.`;
}

/** The limit as typed: undefined is "no limit", null is not a usable number. */
export function limitValue(text: string): number | undefined | null {
  if (text.trim() === "") return undefined;
  const n = Number(text);
  return Number.isInteger(n) && n >= 1 ? n : null;
}

export function canContinue(plan: AdvancePlan | null | undefined): boolean {
  return !!plan && !plan.needs_tiers && plan.companies.length > 0;
}

export function planSummary(plan: AdvancePlan): string {
  const n = plan.companies.length;
  if (n === 0) return "No company of these tiers can be selected.";
  const hunter = plan.hunter?.remaining;
  return `${n} ${n === 1 ? "company" : "companies"}, ${plan.to_qualify} to qualify, up to ${plan.max_hunter_searches} `
    + `Hunter searches${hunter === null || hunter === undefined ? "" : ` (${hunter} left this month)`}.`
    + (plan.unresearched ? ` ${plan.unresearched} not yet researched are left out.` : "");
}
