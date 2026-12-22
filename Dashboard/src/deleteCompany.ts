/** Wording and error handling for the permanent "Delete company" and "Delete prospect" actions.
 *
 *  Pure: the confirmation a person reads is built from the server's own count of what would be removed
 *  (GET .../delete-plan), so it never promises more or less than the delete does. */

import type { CompanyDeletePlan, CompanyDeleteResult } from "./agents/research";
import type { ProspectDeletePlan, ProspectDeleteResult } from "./agents/outreach";

export interface DeleteSummary {
  intro: string;
  /** What is permanently removed. */
  removes: string[];
  /** What stays, and why. */
  keeps: string[];
  /** Things to read twice before confirming. */
  warnings: string[];
  /** When set, the delete cannot go ahead right now and the confirm button is disabled. */
  blocked: string | null;
  /** The plan has not arrived yet: the confirmation shows a wait message and cannot be confirmed. */
  loading: boolean;
  /** Items were already sent or answered: the request must say the person knows their history goes too. */
  needsAcknowledgement: boolean;
}

const STAGE_WORDS: Record<string, string> = {
  needs_review: "needs review", pending: "pending", sent: "sent", waiting: "waiting for a reply",
  replied: "replied", booked: "booked", not_interested: "declined", bounced: "bounced",
  failed: "send failed",
};

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function who(name: string | null | undefined, domain: string): string {
  return name && name !== domain ? `${name} (${domain})` : domain;
}

function stageBreakdown(byStage: Record<string, number>): string {
  const parts = Object.entries(byStage).filter(([, n]) => n > 0)
    .map(([stage, n]) => `${n} ${STAGE_WORDS[stage] || stage}`);
  return parts.length ? ` (${parts.join(", ")})` : "";
}

/** What Outreach would remove, as lines for the "removes" list. */
function outreachRemoves(plan: ProspectDeletePlan): string[] {
  const lines: string[] = [];
  if (plan.found) lines.push("its Outreach prospect record");
  if (plan.items > 0) {
    lines.push(`${plural(plan.items, "campaign item")}${stageBreakdown(plan.items_by_stage)}, with their email drafts`);
  }
  if (plan.drafts > 0) lines.push(`${plural(plan.drafts, "saved draft revision")}`);
  if (plan.messages > 0) lines.push(`${plural(plan.messages, "conversation message")}`);
  if (plan.events > 0) lines.push(`${plural(plan.events, "audit event")} of those items (their stage and recipient history)`);
  return lines;
}

function outreachKeeps(plan: ProspectDeletePlan): string[] {
  const lines: string[] = [];
  for (const c of plan.campaigns) {
    lines.push(c.items_left === 0
      ? `Campaign "${c.name}" stays, with no items left`
      : `Campaign "${c.name}" stays, with its ${plural(c.items_left, "other item")}`);
  }
  if (plan.bookings_kept > 0) {
    lines.push(`${plural(plan.bookings_kept, "Calendly booking")} (a real meeting), un-linked and shown as unmatched`);
  }
  return lines;
}

function engagedWarning(n: number): string {
  return `${plural(n, "campaign item")} already ${n === 1 ? "was" : "were"} sent or answered. Deleting removes ` +
    "that email and reply history for good.";
}

/** The confirmation for deleting a company from the whole active system. `plan` is null while it loads. */
export function companyDeleteSummary(name: string, domain: string, plan: CompanyDeletePlan | null): DeleteSummary {
  const intro = `Permanently delete ${who(name, domain)} from the whole system? It disappears from Research and ` +
    "Outreach, and a future research run can discover it again as a new company.";
  const keepsAlways = ["The append-only history of past research (kept for audit)"];
  if (!plan) {
    return { intro, removes: [], keeps: keepsAlways, warnings: [], blocked: null, loading: true,
             needsAcknowledgement: false };
  }
  const r = plan.research;
  const removes: string[] = [
    "its research record, with all its research results and evidence",
    ...(r.scores > 0 ? [`its scores${r.runs > 1 ? ` in ${plural(r.runs, "run")}` : ""}`] : []),
    ...(r.qualifications > 0 ? [plural(r.qualifications, "qualification")] : []),
    ...(r.job_postings > 0 ? [plural(r.job_postings, "job posting")] : []),
    ...(r.contacts > 0 ? [plural(r.contacts, "contact")] : []),
    ...(r.saved_companies > 0 ? ["its saved-list entry"] : []),
  ];
  const keeps = [...keepsAlways];
  const warnings: string[] = [];
  let blocked: string | null = plan.refusal;
  let needsAcknowledgement = false;

  const o = plan.outreach;
  if (o.status === "ok") {
    removes.push(...outreachRemoves(o));
    keeps.push(...outreachKeeps(o));
    if (o.engaged_items > 0) {
      warnings.push(engagedWarning(o.engaged_items));
      needsAcknowledgement = true;
    }
    if (o.items === 0 && !o.found) keeps.push("Nothing in Outreach: it never imported this company");
  } else if (o.status === "unreachable") {
    blocked = blocked ?? "Outreach can't be reached, so the company can't be deleted from the whole system right " +
      `now. Nothing would be removed.${o.error ? ` (${o.error})` : ""}`;
  }
  return { intro, removes, keeps, warnings, blocked, loading: false, needsAcknowledgement };
}

/** The confirmation for deleting a prospect from Outreach. Its research stays in the Research Agent, so a later
 *  import of a run that still has the company can bring it back: both are said in plain words. */
export function prospectDeleteSummary(name: string, domain: string, plan: ProspectDeletePlan | null): DeleteSummary {
  const intro = `Permanently delete ${who(name, domain)} from Outreach only? It disappears from Prospects and from ` +
    "every campaign board. Its Research record is NOT deleted.";
  const keeps = ["Its Research record (research, scores and contacts) is not deleted. To remove the company " +
                 "everywhere, delete it from Research instead"];
  if (!plan) {
    return { intro, removes: [], keeps, warnings: [], blocked: null, loading: true,
             needsAcknowledgement: false };
  }
  const warnings: string[] = [];
  if (plan.engaged_items > 0) warnings.push(engagedWarning(plan.engaged_items));
  warnings.push("This prospect may reappear after a future import: importing a research run that still " +
                "contains this company adds it back as a new prospect.");
  return { intro, removes: outreachRemoves(plan), keeps: [...keeps, ...outreachKeeps(plan)], warnings,
           blocked: null, loading: false, needsAcknowledgement: plan.engaged_items > 0 };
}

/** One line for the toast / banner after a company delete, saying what actually went. */
export function companyDeletedText(result: CompanyDeleteResult): string {
  const o = result.outreach;
  const parts: string[] = [];
  if (o.status === "ok" && (o.items_removed || o.prospects_removed)) {
    parts.push(`Removed from Outreach too (${plural(o.items_removed ?? 0, "campaign item")}).`);
  }
  parts.push(result.also_claimed_by.length
    ? `${result.also_claimed_by.join(", ")} also lists ${result.domain} as its own address, so a future run may still treat it as that company.`
    : "A future research run can discover it again.");
  return parts.join(" ");
}

export function prospectDeletedText(result: ProspectDeleteResult): string {
  if (!result.found) return "It was already gone from Outreach.";
  return `Removed ${plural(result.items_removed, "campaign item")} and their drafts and history.`;
}

/** Kept for callers that only have a name and a domain: the short confirmation, before any plan exists. */
export function deleteCompanyMessage(name: string, domain: string): string {
  return companyDeleteSummary(name, domain, null).intro + " This cannot be undone.";
}

/** The server's own explanation from a failed request ("409 Conflict: {\"detail\": ...}"). */
export function deleteErrorMessage(error: unknown): string {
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
