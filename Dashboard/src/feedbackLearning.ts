/** Plain-language wording for the Feedback pipeline tab (Learning page). Pure functions, so the honest statements the
 *  page makes -- what is recorded, what could not be concluded, what reached Gemini -- are tested rather than eyeballed.
 *  Nothing here invents a number: every figure comes from the API, and a missing one is said to be missing. */

import type {
  FeedbackExamples, FeedbackOverview, FeedbackPatterns, Lineage, OutcomeBlock, PromptUsage, SnapshotKind,
} from "./agents/learning";

export type StepState = "working" | "waiting" | "blocked";
export interface PipelineStep { key: "capture" | "analysis" | "prompts" | "outcomes"; title: string; state: StepState; text: string }

export const SNAPSHOT_LABEL: Record<SnapshotKind, string> = {
  ai_draft: "AI draft",
  revision: "AI rewrite (on a person's instruction)",
  human_edit: "Human-edited draft",
  system_edit: "Greeting updated by the system",
  approved: "Approved version",
  sent: "Sent version",
};

export const LINEAGE_LABEL: Record<Lineage, string> = {
  edited: "Human-edited",
  unedited_ai: "Unedited AI",
  unknown: "Lineage not recorded",
};

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

export function pct(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : `${value}%`;
}

/** The four stages of the loop, each saying plainly whether it is working yet and why not. */
export function pipelineSteps(o: FeedbackOverview, usage: PromptUsage | undefined): PipelineStep[] {
  const migration = o.migration.applied;
  const cap = o.capture;
  const active = (usage?.insights ?? []).filter((i) => i.in_prompts_now).length;
  const reached = usage?.total_prompts_with_guidance ?? 0;
  const t = o.thresholds;
  return [
    {
      key: "capture", title: "1. Capture",
      state: !migration ? "blocked" : cap.capture_failures > 0 ? "waiting" : "working",
      text: !migration
        ? `Not recording yet: apply migration ${o.migration.file}.`
        : `${plural(cap.snapshots, "snapshot")} of ${plural(cap.items_with_snapshots, "email")}; ${plural(cap.items_with_original_ai, "original AI draft")} kept.`
          + (cap.capture_failures > 0 ? ` ${plural(cap.capture_failures, "capture failure")} logged — see the item audit trail.` : ""),
    },
    {
      key: "analysis", title: "2. Analysis",
      state: !migration ? "blocked" : cap.comparable_edit_pairs >= t.min_edits_for_pattern ? "working" : "waiting",
      text: cap.comparable_edit_pairs >= t.min_edits_for_pattern
        ? `${plural(cap.comparable_edit_pairs, "edit")} compared with their AI drafts; recurring habits are reported.`
        : `${plural(cap.comparable_edit_pairs, "edit")} with a recorded AI draft so far; at least ${t.min_edits_for_pattern} are needed before a habit is reported.`,
    },
    {
      key: "prompts", title: "3. Gemini prompts",
      state: !migration && o.examples.eligible === 0 ? "blocked" : active > 0 || o.examples.eligible > 0 ? "working" : "waiting",
      text: `${plural(active, "insight")} and up to ${o.examples.enabled ? plural(Math.min(o.examples.max_per_prompt, o.examples.eligible), "example") : "0 examples (switched off)"} go into each draft prompt; `
        + `guidance has been included in ${plural(reached, "prompt")}.`,
    },
    {
      key: "outcomes", title: "4. Outcomes",
      state: o.outcomes.mature >= t.min_group_size * 2 ? "working" : "waiting",
      text: `${plural(o.outcomes.sent, "email")} sent, ${o.outcomes.mature} old enough (${t.maturity_days}+ days) to count in a reply rate. `
        + (o.outcomes.mature >= t.min_group_size * 2 ? "Edited and unedited emails can be compared." : "Too few to say whether editing helps."),
    },
  ];
}

export function outcomeLine(b: OutcomeBlock): string {
  if (b.n === 0) return "no emails yet";
  return `${b.n} sent · ${b.replied} replied (${pct(b.reply_rate)}) · ${b.positive} positive (${pct(b.positive_rate)}) · ${b.declined} declined`;
}

/** What the page says about edited vs unedited emails; never a result the data cannot support. */
export function comparisonStatement(p: FeedbackPatterns): string {
  const c = p.edited_vs_unedited;
  if (!c.comparable) return c.statement;
  const a = c.edited.reply_rate, b = c.unedited_ai.reply_rate;
  if (a === null || b === null || a === b) return `${c.statement} The two groups have the same reply rate.`;
  const better = a > b ? "Human-edited" : "Unedited AI";
  return `${c.statement} ${better} emails have the higher reply rate (${pct(a)} vs ${pct(b)}). This is an observed difference between groups, not proof that editing causes it.`;
}

export function patternStatusLabel(status: "active" | "not_recurring" | "insufficient_data", n: number, minEdits: number): string {
  if (status === "active") return "Recurring habit";
  if (status === "not_recurring") return "Seen, but not a recurring habit";
  return `Too few edits yet (${n} of ${minEdits})`;
}

/** The sentence for the "examples" card: how many exist and what they are NOT. */
export function examplesStatement(_examples: FeedbackExamples | undefined, o: FeedbackOverview): string {
  const ex = o.examples;
  if (ex.eligible === 0) return "No human-written examples are available yet, so Gemini is given none.";
  return `${plural(ex.eligible, "human-written email")} can be shown to Gemini as style examples (at most ${ex.max_per_prompt} per prompt, `
    + `redacted, never from the same company). ${ex.with_positive_reply} ${ex.with_positive_reply === 1 ? "has" : "have"} a recorded positive reply; `
    + `${ex.style_only} ${ex.style_only === 1 ? "is" : "are"} style examples only — being sent or approved is not treated as success.`;
}

export function promptInclusion(i: { in_prompts_now: boolean; included_in_prompts: number; why_not: string | null }): string {
  if (i.in_prompts_now) {
    return i.included_in_prompts > 0 ? `In Gemini's prompt now · included in ${plural(i.included_in_prompts, "prompt")}` : "In Gemini's prompt now · not yet included in a draft";
  }
  return `Not in prompts${i.why_not ? `: ${i.why_not}` : ""}`;
}

export function snapshotMeta(s: { source: string; actor: string; backfilled: boolean; created_at: string | null }): string {
  const when = s.created_at ? new Date(s.created_at).toLocaleString() : "time not recorded";
  return `${when} · ${s.actor} · ${s.source}${s.backfilled ? " · kept from existing data (original AI draft not recorded)" : ""}`;
}
