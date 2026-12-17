/** Wording and arithmetic for the manual Top N refill (see Research_Agent `csg/refill.py`). Nothing here talks
 *  to the server; the panel in components/TopNRefill.tsx shows these strings and the server re-checks them. */
import type { HunterBudget, RefillCandidate, RefillPlan } from "./agents/research";

export function emptyPlacesText(plan: Pick<RefillPlan, "needs_contact" | "open_slots" | "top_n">): string {
  const n = plan.needs_contact.length;
  const noun = n === 1 ? "company" : "companies";
  const open = plan.open_slots;
  return (
    `${n} selected ${noun} ha${n === 1 ? "s" : "ve"} no usable email, so ${n === 1 ? "it was" : "they were"} not handed to Outreach. ` +
    `${open} place${open === 1 ? "" : "s"} can be filled with the next-ranked companies.`
  );
}

/** What one replacement would cost in Hunter searches, in words. */
export function candidateCostText(c: Pick<RefillCandidate, "contact" | "max_searches">): string {
  if (c.contact === "has_email" || c.max_searches === 0) return "Email already stored — no search";
  return `Up to ${c.max_searches} Hunter searches`;
}

/** The most Hunter searches the chosen replacements could spend. */
export function maxSearches(candidates: RefillCandidate[], chosen: ReadonlySet<string>): number {
  return candidates.filter((c) => chosen.has(c.domain)).reduce((sum, c) => sum + c.max_searches, 0);
}

export function budgetText(hunter: HunterBudget | null, needed: number): string {
  if (!hunter || hunter.used_this_month === null || hunter.remaining === null) {
    return needed
      ? `This month's Hunter use could not be read. These companies could use up to ${needed} searches.`
      : "No Hunter search is needed.";
  }
  const month = `${hunter.used_this_month} of ${hunter.monthly_limit} Hunter searches used this month (${hunter.remaining} left)`;
  return needed ? `${month}. This would use up to ${needed}.` : `${month}. No search is needed for these companies.`;
}

export function overBudget(hunter: HunterBudget | null, needed: number): boolean {
  return !!hunter && hunter.remaining !== null && needed > hunter.remaining;
}

/** Whether Confirm may be pressed: something is chosen, the month has room, and any search was approved. */
export function canConfirm(plan: RefillPlan, chosen: ReadonlySet<string>, approved: boolean): boolean {
  const needed = maxSearches(plan.candidates, chosen);
  if (chosen.size === 0 || overBudget(plan.hunter, needed)) return false;
  return needed === 0 || approved;
}

export function confirmLabel(chosenCount: number, needed: number): string {
  const add = `Add ${chosenCount} ${chosenCount === 1 ? "company" : "companies"}`;
  return needed ? `${add} and search Hunter (up to ${needed})` : add;
}

/** The server's own explanation from a failed request ("409 Conflict: {\"detail\": ...}"). */
export function refillErrorMessage(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  const start = text.indexOf("{");
  if (start >= 0) {
    try {
      const detail = (JSON.parse(text.slice(start)) as { detail?: unknown }).detail;
      if (typeof detail === "string") return detail;
    } catch {
      // not JSON: show the message as it came
    }
  }
  return text;
}

export function doneText(added: number, searches: number, jobStarted: boolean): string {
  const base = `${added} ${added === 1 ? "company" : "companies"} added to the Top N.`;
  return jobStarted
    ? `${base} Hunter is being searched for up to ${searches} lookups; progress shows at the top.`
    : `${base} No Hunter search was needed.`;
}
