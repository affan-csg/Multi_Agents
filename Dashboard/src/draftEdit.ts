/** What a person is told, and how the card is patched, right after a draft changed (revise, save by hand,
 *  re-check). The server decides; this only says it. */

import type { DraftEditOutcome, OutreachItem } from "./agents/outreach";
import { HOLD_LABEL, type HoldReason } from "./recipientHold";

/** The fields of the card the server just recomputed. Nothing here is guessed in the browser. */
export function cardPatch(
  outcome: DraftEditOutcome,
  draft: { subject: string; body: string; personalized_from: string },
): Partial<OutreachItem> {
  return {
    subject: draft.subject,
    body: draft.body,
    personalized_from: draft.personalized_from,
    stage: outcome.stage,
    to_email: outcome.to_email ?? null,
    recipient: outcome.recipient,
    recipient_status: outcome.recipient_status,
    verification: outcome.verification,
    recipient_approved: outcome.recipient_approved,
    send_blocked: outcome.send_blocked,
    hold_reasons: outcome.hold_reasons,
    // The automatic check of the text just saved (information only); kept as it is when the server sent none.
    ...(outcome.draft_quality === undefined ? {} : { draft_quality: outcome.draft_quality }),
  };
}

function labels(reasons: string[]): string {
  return reasons.map((r) => HOLD_LABEL[r as HoldReason] ?? r.replace(/_/g, " ")).join(", ");
}

/** One sentence for the outcome, or null when the edit changed nothing about where the card stands. */
export function editOutcomeText(outcome: DraftEditOutcome): string | null {
  if (outcome.returned_to_review) {
    return "You changed an approved email, so it went back to Needs review. Approve it again before it can be sent. Nothing was sent.";
  }
  if (outcome.personalization === "unresolved") {
    const why = outcome.problem_messages.length ? outcome.problem_messages.join("; ") : "it is not personalized yet";
    return `Saved, but it stays in Needs review: ${why}.`;
  }
  if (outcome.personalization === "resolved" && outcome.still_held_for.length) {
    return `The message is personalized, but it stays in Needs review for another reason: ${labels(outcome.still_held_for)}.`;
  }
  if (outcome.personalization === "resolved") {
    return "Saved. The message is personalized, but it stays in Needs review until you approve it. Nothing was sent.";
  }
  return null;
}

export function isError(outcome: DraftEditOutcome): boolean {
  return outcome.personalization === "unresolved";
}
