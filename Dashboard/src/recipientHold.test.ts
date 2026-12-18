import { describe, expect, it } from "vitest";
import {
  HOLD_EXPLANATION, HOLD_LABEL, RECIPIENT_REASONS, bulkRedraftSummary, describeSendResult, holdExplanation, holdSummary,
  keptDraftNotice, pendingNote, sendBlockSummary,
} from "./recipientHold";
import { describeDiscoverResult } from "./discoverResult";

describe("hold reasons", () => {
  it("counts each reason among the held items only", () => {
    expect(
      holdSummary([
        { stage: "needs_review", hold_reasons: ["needs_contact", "weak_research"] },
        { stage: "needs_review", hold_reasons: ["weak_research"] },
        { stage: "needs_review", hold_reasons: ["accept_all_recipient"] },
        { stage: "pending", hold_reasons: [] },
      ]),
    ).toBe("3 prospects need review: 1 contact needed, 1 accept-all email, 2 weak research");
  });

  it("tells every kind of recipient problem apart", () => {
    const labels = RECIPIENT_REASONS.map((r) => HOLD_LABEL[r]);
    expect(new Set(labels).size).toBe(labels.length);
    expect(HOLD_LABEL.invalid_recipient).toBe("Invalid email");
    expect(HOLD_LABEL.accept_all_recipient).toBe("Accept-all email");
    expect(HOLD_LABEL.unknown_recipient).toBe("Unverified email");
    expect(HOLD_EXPLANATION.accept_all_recipient).toContain("approve this exact address");
    expect(HOLD_EXPLANATION.invalid_recipient).toContain("cannot be approved or sent");
  });

  it("says nothing when nothing is held, and copes with an older server", () => {
    expect(holdSummary([{ stage: "pending" }])).toBeNull();
    expect(holdSummary([{ stage: "needs_review" }])).toBe("1 prospect needs review");
  });

  it("names and explains every reason", () => {
    expect(Object.keys(HOLD_EXPLANATION).sort()).toEqual(Object.keys(HOLD_LABEL).sort());
    expect(HOLD_LABEL.needs_contact).toBe("Contact needed");
    expect(HOLD_EXPLANATION.needs_contact).toContain("cannot be approved or sent");
  });
});

describe("pending items Send would hold", () => {
  it("counts them apart from the review column", () => {
    const items = [
      { stage: "pending", send_blocked: true, hold_reasons: ["accept_all_recipient" as const] },
      { stage: "pending", send_blocked: true, hold_reasons: ["recipient_changed" as const] },
      { stage: "pending", send_blocked: false, hold_reasons: [] },
      { stage: "needs_review", hold_reasons: ["needs_contact" as const] },
    ];
    expect(sendBlockSummary(items)).toBe(
      "2 pending prospects will be held at Send: 1 accept-all email, 1 recipient changed",
    );
    expect(sendBlockSummary([{ stage: "pending" }])).toBeNull();
    expect(holdSummary(items)).toBe("1 prospect needs review: 1 contact needed");
  });

  it("shows how a ready recipient was cleared", () => {
    expect(pendingNote({ stage: "pending", recipient_status: "valid" })).toEqual({ label: "Verified email", tone: "ok" });
    expect(pendingNote({ stage: "pending", recipient_status: "unverified", recipient_approved: true }))
      .toEqual({ label: "Approved unverified email", tone: "warn" });
    expect(pendingNote({ stage: "pending", recipient_status: "unverified", send_blocked: true })).toBeNull();
    expect(pendingNote({ stage: "needs_review", recipient_status: "valid" })).toBeNull();
  });

  it("reports what Send held back, and nothing when it held nothing", () => {
    expect(describeSendResult({ sent: 3, held: { "onetrust.com": "an accept-all address" } })).toBe(
      "1 prospect was not sent and moved back to Needs Review: onetrust.com (an accept-all address)",
    );
    expect(describeSendResult({ sent: 3, held: {} })).toBeNull();
    expect(describeSendResult({ sent: 3 })).toBeNull();
    expect(describeSendResult(null)).toBeNull();
  });
});

describe("run result", () => {
  it("reports how many selected companies are waiting for a contact", () => {
    const { message } = describeDiscoverResult({ needs_contact: ["id.me", "callrail.com"] });
    expect(message).toContain("2 selected companies have no contact yet and wait in Outreach's Manual Review as \"Contact needed\": id.me, callrail.com");
    expect(describeDiscoverResult({ needs_contact: [] }).message).not.toContain("no contact yet");
  });
});

describe("why a draft is generic (model failure visibility)", () => {
  const quota = { code: "quota_daily", message: "Gemini's daily quota is exhausted; it resets within a day" };

  it("adds the recorded reason to the generic-draft explanation, and only to it", () => {
    const text = holdExplanation("generic_draft", { draft_failure: quota });
    expect(text.startsWith(HOLD_EXPLANATION.generic_draft)).toBe(true);
    expect(text).toContain("Why: Gemini's daily quota is exhausted");
    expect(holdExplanation("weak_research", { draft_failure: quota })).toBe(HOLD_EXPLANATION.weak_research);
  });

  it("is unchanged for an item with no recorded reason (an older server)", () => {
    expect(holdExplanation("generic_draft")).toBe(HOLD_EXPLANATION.generic_draft);
    expect(holdExplanation("generic_draft", { draft_failure: null })).toBe(HOLD_EXPLANATION.generic_draft);
  });

  it("names the reason in the bulk re-draft result and no longer mentions a web search", () => {
    const text = bulkRedraftSummary({
      checked: 3, upgraded: 1, still_generic: 2,
      failure_message: { no_key: "GEMINI_API_KEY is not set, so no model call was made" },
    });
    expect(text).toBe(
      "Checked 3 — 1 now personalized, 2 still generic (personalization failed: GEMINI_API_KEY is not set, so no model call was made).",
    );
    expect(text).not.toContain("web search");
    expect(bulkRedraftSummary({ checked: 0, upgraded: 0, still_generic: 0 })).toBe("No generic drafts to re-draft.");
    expect(bulkRedraftSummary({ checked: 2, upgraded: 2, still_generic: 0 })).toBe("Checked 2 — 2 now personalized.");
  });

  it("says existing drafts were kept when a failed re-draft left them alone", () => {
    expect(bulkRedraftSummary({ checked: 1, upgraded: 0, still_generic: 1, kept_existing: 1,
      failure_message: { auth: "Gemini rejected the API key" } })).toContain("Existing drafts were left unchanged.");
    expect(keptDraftNotice({ code: "unavailable", message: "Gemini was temporarily unavailable" })).toBe(
      "The re-draft failed, so your existing email was kept unchanged: Gemini was temporarily unavailable.");
    expect(keptDraftNotice(null)).toBe("The re-draft failed, so your existing email was kept unchanged.");
  });
});

describe("a draft the automatic check still finds problems with", () => {
  it("is a hold reason with a label and an explanation, and is counted like the others", () => {
    expect(HOLD_LABEL.draft_quality).toBe("Draft needs fixes");
    expect(HOLD_EXPLANATION.draft_quality).toContain("You can still approve it");
    expect(holdSummary([
      { stage: "needs_review", hold_reasons: ["draft_quality"] },
      { stage: "needs_review", hold_reasons: ["awaiting_approval"] },
    ])).toBe("2 prospects need review: 1 draft needs fixes, 1 awaiting approval");
  });

  it("is never a reason Send would hold a pending card", () => {
    expect(RECIPIENT_REASONS).not.toContain("draft_quality");
    expect(sendBlockSummary([{ stage: "pending", send_blocked: false, hold_reasons: ["draft_quality"] }])).toBeNull();
  });
});

describe("a Send that hands a card back to a person", () => {
  it("says why for a card that had no stored email, and for one whose check could not run", () => {
    const text = describeSendResult({ held: {
      "a.example": "no stored email: drafted and checked now, returned to review for a person to read",
      "b.example": "its quality check could not be run (RuntimeError): check the draft, then approve it again",
    } });
    expect(text).toContain("2 prospects were not sent and moved back to Needs Review");
    expect(text).toContain("a.example (no stored email: drafted and checked now");
    expect(text).toContain("b.example (its quality check could not be run");
  });
});
