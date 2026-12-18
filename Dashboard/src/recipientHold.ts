/** Why an unsent outreach item is held, or would be held at Send, as the Outreach Agent reports it
 *  (`hold_reasons` on GET /campaigns/{id}/items). */

export type HoldReason =
  | "needs_contact"
  | "invalid_recipient"
  | "accept_all_recipient"
  | "unknown_recipient"
  | "unsuitable_recipient"
  | "recipient_changed"
  | "weak_research"
  | "generic_draft"
  | "awaiting_approval";

export type RecipientStatus = "valid" | "unverified" | "missing";

export const HOLD_LABEL: Record<HoldReason, string> = {
  needs_contact: "Contact needed",
  invalid_recipient: "Invalid email",
  accept_all_recipient: "Accept-all email",
  unknown_recipient: "Unverified email",
  unsuitable_recipient: "Not a recruiting contact",
  recipient_changed: "Recipient changed",
  weak_research: "Weak research",
  generic_draft: "Generic draft",
  awaiting_approval: "Awaiting approval",
};

export const HOLD_EXPLANATION: Record<HoldReason, string> = {
  needs_contact:
    "There is no contact for this company yet. Use Add contact & write email to add who you will write to (and write the email yourself); until then it cannot be approved or sent.",
  invalid_recipient:
    "The stored email address is invalid, so it cannot be approved or sent. Find another contact in Research, then import the run again.",
  accept_all_recipient:
    "This company's mail server accepts every address, so Hunter cannot confirm this one exists. It is sent only after you approve this exact address.",
  unknown_recipient:
    "Hunter could not verify this address. It is sent only after you approve this exact address.",
  unsuitable_recipient:
    "This person's role has no part in recruiting partnerships (benefits, payroll, engineering ...). Change the recipient to a recruiting contact, or approve this person anyway if you know they are right.",
  recipient_changed:
    "The contact for this company changed after the draft was written. Check the draft is right for the new recipient, then approve it again.",
  weak_research: "The research behind this draft is thin or weakly sourced. Read it before approving.",
  generic_draft:
    "This is the generic fallback template: personalizing it failed. Re-draft it, edit it, or approve it as it is.",
  awaiting_approval: "This draft is waiting for a person to approve it.",
};

/** Reasons that mean the recipient itself is the problem (not the research or the draft). */
export const RECIPIENT_REASONS: HoldReason[] = [
  "needs_contact", "invalid_recipient", "accept_all_recipient", "unknown_recipient", "unsuitable_recipient", "recipient_changed",
];

type Held = {
  stage: string;
  hold_reasons?: HoldReason[];
  send_blocked?: boolean;
  recipient_status?: RecipientStatus;
  recipient_approved?: boolean;
};

/** "3 prospects need review: 1 needs contact, 2 weak research" -- or null when none is held. */
export function holdSummary(items: Held[]): string | null {
  const held = items.filter((i) => i.stage === "needs_review");
  if (held.length === 0) return null;
  const counts = (Object.keys(HOLD_LABEL) as HoldReason[])
    .map((reason) => ({ reason, n: held.filter((i) => i.hold_reasons?.includes(reason)).length }))
    .filter((c) => c.n > 0)
    .map((c) => `${c.n} ${HOLD_LABEL[c.reason].toLowerCase()}`);
  const head = `${held.length} prospect${held.length === 1 ? " needs" : "s need"} review`;
  return counts.length ? `${head}: ${counts.join(", ")}` : head;
}

/** Pending items Send would hold back and return to review (an address nobody approved, one that changed or
 *  that cannot be used): "2 pending prospects will be held at Send: 1 accept-all email, 1 recipient changed". */
export function sendBlockSummary(items: Held[]): string | null {
  const blocked = items.filter((i) => i.stage === "pending" && i.send_blocked);
  if (blocked.length === 0) return null;
  const counts = RECIPIENT_REASONS
    .map((reason) => ({ reason, n: blocked.filter((i) => i.hold_reasons?.includes(reason)).length }))
    .filter((c) => c.n > 0)
    .map((c) => `${c.n} ${HOLD_LABEL[c.reason].toLowerCase()}`);
  const head = `${blocked.length} pending prospect${blocked.length === 1 ? " will" : "s will"} be held at Send`;
  return counts.length ? `${head}: ${counts.join(", ")}` : head;
}

/** What a pending card says about its recipient: the reasons Send would hold it, or how it is cleared. */
export function pendingNote(item: Held): { label: string; tone: "warn" | "ok" } | null {
  if (item.stage !== "pending") return null;
  if (item.send_blocked) return null; // the hold chips say it
  if (item.recipient_status === "valid") return { label: "Verified email", tone: "ok" };
  if (item.recipient_status === "unverified" && item.recipient_approved) {
    return { label: "Approved unverified email", tone: "warn" };
  }
  return null;
}

/** What Send reports when it returns items to review ({ held: { domain: reason } } on the send job). */
export function describeSendResult(result: Record<string, unknown> | null | undefined): string | null {
  const held = result && typeof result === "object" ? (result as { held?: Record<string, string> }).held : undefined;
  const entries = held ? Object.entries(held) : [];
  if (entries.length === 0) return null;
  return (
    `${entries.length} prospect${entries.length === 1 ? " was" : "s were"} not sent and moved back to Needs Review: ` +
    entries.map(([domain, why]) => `${domain} (${why})`).join("; ")
  );
}
