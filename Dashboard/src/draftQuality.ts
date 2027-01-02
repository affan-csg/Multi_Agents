/** The automatic quality check of an email draft, as the Outreach Agent records it (`draft_quality` on a card).
 *
 *  It is INFORMATION: it never approves, holds, blocks or sends anything, and an email with errors can still be
 *  approved by a person. This file only decides how it is worded. */

export interface DraftQualityIssue {
  code: string;
  severity: "error" | "warning";
  message: string;
  category?: string;
  /** The offending words or numbers, or the company a repeated draft matches. */
  detail?: string;
}

export interface DraftQuality {
  ok: boolean;
  errors: number;
  warnings: number;
  issues: DraftQualityIssue[];
  /** Other drafts of the same campaign this one resembles (repetition check). */
  similar_to?: { company: string; kind: string; similarity: number }[];
  source?: string;
  checked_at?: string;
  /** A first draft with problems was rewritten once to fix them. */
  repaired?: boolean;
}

export type QualityTone = "ok" | "warn" | "error";

/** A short chip for a card: "Checked", "2 warnings", "1 error, 2 warnings" -- or null when never checked. */
export function qualityChip(q?: DraftQuality | null): { label: string; tone: QualityTone } | null {
  if (!q) return null;
  if (q.ok || (q.errors === 0 && q.warnings === 0)) return { label: "Checked", tone: "ok" };
  const parts = [
    q.errors ? `${q.errors} error${q.errors === 1 ? "" : "s"}` : null,
    q.warnings ? `${q.warnings} warning${q.warnings === 1 ? "" : "s"}` : null,
  ].filter(Boolean);
  return { label: parts.join(", "), tone: q.errors ? "error" : "warn" };
}

/** Whether a card still shows what the automatic check found: only while a person has not approved it. Once it is
 *  Pending the review is done, so neither the card, its drawer nor the campaign banners repeat those findings. An
 *  edit takes the card back to Needs Review, where they show again. */
export function showsReviewIssues(item: { stage: string }): boolean {
  return item.stage === "needs_review";
}

/** A draft in review with an email but no recorded check (made before the check existed, or the record was lost). */
export function isUnchecked(item: { stage: string; subject?: string | null; body?: string | null; draft_quality?: DraftQuality | null }): boolean {
  return showsReviewIssues(item) && !item.draft_quality
    && Boolean((item.subject ?? "").trim()) && Boolean((item.body ?? "").trim());
}

/** "3 drafts have not been checked yet", or null when every draft in review has a check. */
export function uncheckedSummary(items: { stage: string; subject?: string | null; body?: string | null; draft_quality?: DraftQuality | null }[]): string | null {
  const n = items.filter(isUnchecked).length;
  return n ? `${n} draft${n === 1 ? " has" : "s have"} not been checked yet` : null;
}

/** One readable line per issue, errors first: "Error: The email says ... (guarantee)". */
export function qualityLines(q?: DraftQuality | null): string[] {
  if (!q) return [];
  const order = (i: DraftQualityIssue) => (i.severity === "error" ? 0 : 1);
  return [...q.issues]
    .sort((a, b) => order(a) - order(b))
    .map((i) => `${i.severity === "error" ? "Error" : "Warning"}: ${i.message}${i.detail ? ` (${i.detail})` : ""}`);
}

/** The sentence that explains what a check means, so nobody reads it as a gate. */
export const QUALITY_FOOTNOTE =
  "This check is automatic and only advises. It does not approve, hold or send anything; you decide whether to approve.";

/** What a person is told after an edit that came with a note, or that was not applied. */
export function reviseNotice(res: { applied?: boolean; note?: string | null }): string | null {
  const note = (res.note ?? "").trim();
  if (res.applied === false) return note || "The change was not applied.";
  return note ? `Note: ${note}` : null;
}

/** Cards in review with something worth a look, for a one-line campaign summary: "3 drafts have warnings, 1 has errors". */
export function qualitySummary(items: { stage: string; draft_quality?: DraftQuality | null }[]): string | null {
  const inReview = items.filter(showsReviewIssues);
  const errors = inReview.filter((i) => (i.draft_quality?.errors ?? 0) > 0).length;
  const warnings = inReview.filter((i) => (i.draft_quality?.errors ?? 0) === 0 && (i.draft_quality?.warnings ?? 0) > 0).length;
  if (!errors && !warnings) return null;
  const bits = [
    errors ? `${errors} draft${errors === 1 ? " has" : "s have"} errors` : null,
    warnings ? `${warnings} ${warnings === 1 ? "has" : "have"} warnings` : null,
  ].filter(Boolean);
  return `${bits.join(", ")} in the automatic check`;
}
