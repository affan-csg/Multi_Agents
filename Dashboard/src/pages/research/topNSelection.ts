import type { DiscoverRequest } from "../../agents/research";

/** How a run chooses the companies that advance: a count, every Tier A, A and B, or A, B and C. One at a time. */
export type TopNMode = "custom" | "tier_a" | "tier_ab" | "tier_abc";

export const TOP_N_MODES: { mode: TopNMode; label: string; sub: string }[] = [
  { mode: "custom", label: "Custom number", sub: "The N highest-scoring Tier A/B companies" },
  { mode: "tier_a", label: "All Tier A", sub: "Every Tier A company, however many" },
  // Non-breaking spaces keep "A + B" / "A + B + C" on one line in narrow cards.
  { mode: "tier_ab", label: "All Tier A\u00a0+\u00a0B", sub: "Every Tier A and Tier B company" },
  { mode: "tier_abc", label: "All Tier A\u00a0+\u00a0B\u00a0+\u00a0C", sub: "Every Tier A, Tier B and Tier C company" },
];

export type SelectionRequest = Pick<DiscoverRequest, "auto_qualify_top" | "auto_qualify_tiers">;

/**
 * What the run form sends for the chosen mode. A count and a tier are never sent together: a tier mode sends
 * only the tier, and the custom mode sends exactly what it always did (an empty field is "use the automatic
 * default cap", so nothing is sent; an explicit 0 means "skip qualify/contacts" and is sent as a real 0).
 */
export function selectionRequest(mode: TopNMode, topN: string, later = false): SelectionRequest {
  // "Choose later": score only, and remember the tiers for "Continue run" (a custom count means Tier A/B).
  if (later) {
    return { auto_qualify_top: 0, auto_qualify_tiers: mode === "tier_a" ? "A" : mode === "tier_abc" ? "ABC" : "AB" };
  }
  if (mode === "tier_a") return { auto_qualify_tiers: "A" };
  if (mode === "tier_ab") return { auto_qualify_tiers: "AB" };
  if (mode === "tier_abc") return { auto_qualify_tiers: "ABC" };
  return { auto_qualify_top: topN.trim() === "" ? undefined : Number(topN) || 0 };
}

/** Whether the chosen mode qualifies anyone (a custom count of 0, or an empty field, does not say so). */
export function selectionQualifies(mode: TopNMode, topN: string): boolean {
  return mode !== "custom" || (Number(topN) || 0) > 0;
}

/** The chosen mode in words, for the form. */
export function selectionLabel(mode: TopNMode, topN: string): string {
  if (mode === "tier_a") return "All Tier A";
  if (mode === "tier_ab") return "All Tier A + B";
  if (mode === "tier_abc") return "All Tier A + B + C";
  const n = Number(topN) || 0;
  return n > 0 ? `Custom number: top ${n}` : "Custom number: none (skip qualify + contacts)";
}

/** What the run will do, for the sentence under the start button. */
export function selectionSentence(mode: TopNMode, topN: string): string {
  if (mode === "tier_a") return "then qualify and find contacts for every Tier A company";
  if (mode === "tier_ab") return "then qualify and find contacts for every Tier A and Tier B company";
  if (mode === "tier_abc") return "then qualify and find contacts for every Tier A, Tier B and Tier C company";
  return `then qualify and find contacts for the top ${Number(topN) || 0}`;
}

/** What the run will do, for the footnote. */
export function selectionFootnote(mode: TopNMode, topN: string): string {
  if (mode === "tier_a") {
    return "Qualify + Hunter.io contacts run automatically for every Tier A company, with no cap on how many (free tier: 25 Hunter.io searches/month).";
  }
  if (mode === "tier_ab") {
    return "Qualify + Hunter.io contacts run automatically for every Tier A and Tier B company, with no cap on how many — this can be many companies and a lot of Hunter.io quota (free tier: 25 Hunter.io searches/month).";
  }
  if (mode === "tier_abc") {
    return "Qualify + Hunter.io contacts run automatically for every Tier A, Tier B and Tier C company, with no cap on how many — this can be many companies and a lot of Hunter.io quota (free tier: 25 Hunter.io searches/month).";
  }
  const n = Number(topN) || 0;
  return n > 0
    ? `Qualify + Hunter.io contacts run automatically for the top ${n} Tier A/B companies (free tier: 25 Hunter.io searches/month). Set "Top N" to 0 to skip.`
    : "Qualify and Hunter.io contacts are skipped this run (Top N is 0) — you can still run them later from a company's page.";
}

/** The count shown on the preview card. */
export function selectionCount(mode: TopNMode, topN: string): string {
  if (mode === "tier_a") return "All A";
  if (mode === "tier_ab") return "All A+B";
  if (mode === "tier_abc") return "All A+B+C";
  return String(Number(topN) || 0);
}
