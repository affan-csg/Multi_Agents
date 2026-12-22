/** One vocabulary for Outreach → Analytics, so the overview tiles, the outcome
 *  bar, the pipeline funnel and the campaign table name and colour things alike.
 *
 *  Three different things were all called "failed"/"bounced" in plain English:
 *  - `not_interested` -- the campaign board's "Failed" column: the email was
 *    sent and the prospect declined (or a person moved the card there). This is
 *    what "Failure rate" means everywhere (legacy /analytics, Learning,
 *    Optimization, and now /analytics/v2).
 *  - `bounced` -- the campaign board's "Bounced" column: our server sent the
 *    email but the destination rejected it as undeliverable (a dead address, a
 *    full mailbox). A delivery problem a corrected address can fix.
 *  - `failed` -- a send error: our own mail server rejected the email, so it
 *    was never delivered at all. Shown as "Send error".
 */

import type { Stage } from "./agents/outreach";
import type { CampaignRow, Outcomes, Rate, Totals } from "./agents/analytics";

/** Where the prospects in scope are right now: one count per board stage. */
export interface PipelineCounts {
  prospects: number;
  stages: Record<Stage, number>;
}

/** The pipeline for the page's filters, from the same summary the overview
 *  uses: the campaign filter picks the rows, and each row is already limited
 *  to the selected account. Stages are current state, so dates do not apply. */
export function pipelineCounts(rows: CampaignRow[], campaignId: string | "all"): PipelineCounts {
  const stages = Object.fromEntries(FUNNEL_ORDER.map((s) => [s, 0])) as Record<Stage, number>;
  let prospects = 0;
  for (const row of rows) {
    if (campaignId !== "all" && row.campaign_id !== campaignId) continue;
    prospects += row.prospects;
    for (const s of FUNNEL_ORDER) stages[s] += row.stages[s] ?? 0;
  }
  return { prospects, stages };
}

/** Cards past Sent: every one of them was sent. A bounced delivery was sent
 *  too (it had to be sent before it could bounce), so it counts here. */
export function sentSoFar(stages: Record<Stage, number>): number {
  return stages.sent + stages.waiting + stages.replied + stages.booked
    + stages.not_interested + stages.bounced;
}

export const STAGE_LABEL: Record<Stage, string> = {
  needs_review: "Needs review",
  pending: "Pending",
  sent: "Sent",
  waiting: "Waiting (follow-up)",
  replied: "Replied",
  booked: "Booked",
  not_interested: "Failed (not interested)",
  bounced: "Bounced",
  failed: "Send error",
};

/** Distinct per stage: no two stages share a colour. */
export const STAGE_COLOR: Record<Stage, string> = {
  needs_review: "#c9cdd8",
  pending: "#4f7df3",
  sent: "#5145e8",
  waiting: "#e8a33d",
  replied: "#23c08b",
  booked: "#8b5cf6",
  not_interested: "#e8734a",
  bounced: "#b4713e",
  failed: "#d94560",
};

/** Board order, with send errors last. */
export const FUNNEL_ORDER: Stage[] = [
  "needs_review", "pending", "sent", "waiting", "replied", "booked", "not_interested", "bounced", "failed",
];

export const OUTCOME_ORDER: Array<keyof Outcomes> = ["no_reply", "replied", "booked", "not_interested", "bounced"];

export const OUTCOME_LABEL: Record<keyof Outcomes, string> = {
  no_reply: "No reply yet",
  replied: "Replied",
  booked: "Booked",
  not_interested: "Failed (not interested)",
  bounced: "Bounced",
};

export const OUTCOME_COLOR: Record<keyof Outcomes, string> = {
  no_reply: "#c9cdd8",
  replied: STAGE_COLOR.replied,
  booked: STAGE_COLOR.booked,
  not_interested: STAGE_COLOR.not_interested,
  bounced: STAGE_COLOR.bounced,
};

export interface Segment {
  key: string;
  label: string;
  value: number;
  color: string;
}

/** "6.7%" -- one decimal, "0%" for nothing, "—" when there is no total. */
export function share(value: number, total: number): string {
  if (!total) return "—";
  const pct = Math.round((1000 * value) / total) / 10;
  return `${pct}%`;
}

/** The outcome of every email sent, as bar segments that add up to `sent`.
 *  Falls back to the separate counts for an older server without `outcomes`. */
export function outcomeSegments(o: Partial<Totals>): Segment[] {
  const sent = o.sent ?? 0;
  const counts: Outcomes = o.outcomes ?? {
    booked: o.bookings ?? 0,
    not_interested: o.not_interested ?? 0,
    bounced: o.bounced ?? 0,
    replied: Math.max(0, (o.replies ?? 0) - (o.bookings ?? 0) - (o.not_interested ?? 0)),
    no_reply: o.no_replies ?? Math.max(0, sent - (o.replies ?? 0) - (o.bounced ?? 0)),
  };
  return OUTCOME_ORDER.map((k) => ({ key: k, label: OUTCOME_LABEL[k], value: counts[k], color: OUTCOME_COLOR[k] }));
}

/** Delivery of the emails attempted: accepted by the mail server vs rejected. */
export function deliverySegments(sent: number, sendErrors: number): Segment[] {
  return [
    { key: "sent", label: "Accepted by the mail server", value: sent, color: STAGE_COLOR.replied },
    { key: "failed", label: "Send error", value: sendErrors, color: STAGE_COLOR.failed },
  ];
}

/** "2 of 30" for a rate, "" when there is none. */
export function fraction(r: Rate | undefined): string {
  return r ? `${r.n} of ${r.d}` : "";
}
