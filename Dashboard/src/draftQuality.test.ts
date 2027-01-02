import { describe, expect, it } from "vitest";
import {
  QUALITY_FOOTNOTE, isUnchecked, qualityChip, qualityLines, qualitySummary, reviseNotice, showsReviewIssues, uncheckedSummary, type DraftQuality,
} from "./draftQuality";
import { cardPatch, redraftPatch } from "./draftEdit";
import type { DraftEditOutcome } from "./agents/outreach";

const clean: DraftQuality = { ok: true, errors: 0, warnings: 0, issues: [] };
const mixed: DraftQuality = {
  ok: false, errors: 1, warnings: 2,
  issues: [
    { code: "generic_language", severity: "warning", message: "Stock phrases make the email read like a template.", detail: "top talent" },
    { code: "banned_claim", severity: "error", message: "The email makes a claim CSG has not approved.", detail: "guarantee" },
    { code: "repetitive_body", severity: "warning", message: "The wording closely matches another draft in this campaign." },
  ],
  similar_to: [{ company: "Initech", kind: "body", similarity: 0.6 }],
};

describe("qualityChip", () => {
  it("is null when the draft was never checked", () => {
    expect(qualityChip(null)).toBeNull();
    expect(qualityChip(undefined)).toBeNull();
  });
  it("says Checked for a clean draft", () => {
    expect(qualityChip(clean)).toEqual({ label: "Checked", tone: "ok" });
  });
  it("counts errors and warnings, errors setting the tone", () => {
    expect(qualityChip(mixed)).toEqual({ label: "1 error, 2 warnings", tone: "error" });
    expect(qualityChip({ ok: false, errors: 0, warnings: 1, issues: [] })).toEqual({ label: "1 warning", tone: "warn" });
  });
});

describe("qualityLines", () => {
  it("lists errors first, with the offending words", () => {
    const lines = qualityLines(mixed);
    expect(lines[0]).toBe("Error: The email makes a claim CSG has not approved. (guarantee)");
    expect(lines).toHaveLength(3);
    expect(lines[2]).toBe("Warning: The wording closely matches another draft in this campaign.");
  });
  it("is empty without a check", () => {
    expect(qualityLines(null)).toEqual([]);
  });
});

describe("the footnote", () => {
  it("says the check only advises and never approves, holds or sends", () => {
    expect(QUALITY_FOOTNOTE).toMatch(/only advises/);
    expect(QUALITY_FOOTNOTE).toMatch(/does not approve, hold or send/);
    expect(QUALITY_FOOTNOTE).toMatch(/you decide/);
  });
});

describe("reviseNotice", () => {
  it("explains a change that was not applied", () => {
    expect(reviseNotice({ applied: false, note: "Not applied: it adds a number." })).toBe("Not applied: it adds a number.");
    expect(reviseNotice({ applied: false })).toBe("The change was not applied.");
  });
  it("shows the model's own note beside an applied change", () => {
    expect(reviseNotice({ applied: true, note: "I left out the nearshore claim." })).toBe("Note: I left out the nearshore claim.");
  });
  it("says nothing when there is nothing to say", () => {
    expect(reviseNotice({ applied: true, note: "" })).toBeNull();
    expect(reviseNotice({})).toBeNull();
  });
});

describe("qualitySummary", () => {
  it("counts only unsent drafts with problems", () => {
    const text = qualitySummary([
      { stage: "needs_review", draft_quality: mixed },
      { stage: "needs_review", draft_quality: { ok: false, errors: 0, warnings: 1, issues: [] } },
      { stage: "pending", draft_quality: clean },
      { stage: "sent", draft_quality: mixed },
      { stage: "needs_review" },
    ]);
    expect(text).toBe("1 draft has errors, 1 has warnings in the automatic check");
  });
  it("leaves out approved cards: their findings were reviewed", () => {
    expect(qualitySummary([{ stage: "pending", draft_quality: mixed }])).toBeNull();
    expect(qualitySummary([{ stage: "pending", draft_quality: mixed }, { stage: "needs_review", draft_quality: mixed }]))
      .toBe("1 draft has errors in the automatic check");
    expect(showsReviewIssues({ stage: "pending" })).toBe(false);
    expect(showsReviewIssues({ stage: "needs_review" })).toBe(true); // an edit brings the card, and its findings, back
  });
  it("is null when nothing needs a look", () => {
    expect(qualitySummary([{ stage: "needs_review", draft_quality: clean }, { stage: "needs_review" }])).toBeNull();
  });
});

describe("cardPatch and the check", () => {
  const base: DraftEditOutcome = {
    stage: "needs_review", promoted: false, personalization: "not_applicable", problems: [], problem_messages: [], still_held_for: [],
  };
  const draft = { subject: "S", body: "B", personalized_from: "revision" };
  it("carries the new check onto the card without moving it", () => {
    const patch = cardPatch({ ...base, draft_quality: mixed }, draft);
    expect(patch.draft_quality).toBe(mixed);
    expect(patch.stage).toBe("needs_review");
    expect(patch.hold_reasons).toBeUndefined();
  });
  it("leaves the card's check alone when the server sent none", () => {
    expect("draft_quality" in cardPatch(base, draft)).toBe(false);
  });
});

describe("drafts with no recorded check", () => {
  const unsent = { stage: "needs_review", subject: "Hello", body: "Hi there" };
  it("is a draft someone could read that has no check", () => {
    expect(isUnchecked(unsent)).toBe(true);
    expect(isUnchecked({ ...unsent, draft_quality: clean })).toBe(false);
    expect(isUnchecked({ ...unsent, stage: "sent" })).toBe(false);
    expect(isUnchecked({ ...unsent, stage: "pending" })).toBe(false);
    expect(uncheckedSummary([{ ...unsent, stage: "pending" }])).toBeNull();
    expect(isUnchecked({ stage: "needs_review", subject: "", body: "" })).toBe(false);
  });
  it("is said once for the campaign", () => {
    expect(uncheckedSummary([unsent, { ...unsent, draft_quality: clean }])).toBe("1 draft has not been checked yet");
    expect(uncheckedSummary([unsent, unsent])).toBe("2 drafts have not been checked yet");
    expect(uncheckedSummary([{ ...unsent, draft_quality: clean }])).toBeNull();
  });
});

describe("redraftPatch: the card repaints from what a redraft answers", () => {
  const base = { subject: "New", body: "New body", personalized_from: "research_data", stage: "needs_review" };
  it("takes the check of the NEW text and the card's current hold reasons", () => {
    const patch = redraftPatch({
      ...base, draft_quality: mixed, hold_reasons: ["awaiting_approval"], recipient: "p@a.com", recipient_status: "valid",
      verification: "valid", recipient_approved: false, send_blocked: false, to_email: "p@a.com",
    });
    expect(patch.draft_quality).toBe(mixed);                      // the chip is no longer the old draft's
    expect(patch.hold_reasons).toEqual(["awaiting_approval"]);
    expect(patch).toMatchObject({ subject: "New", body: "New body", recipient: "p@a.com", to_email: "p@a.com" });
    expect(patch).toHaveProperty("draft_failure", null);
  });
  it("replaces a stale chip even when the new text is clean", () => {
    expect(redraftPatch({ ...base, draft_quality: clean }).draft_quality).toBe(clean);
  });
  it("keeps the previous check and holds when a failed redraft kept the previous email", () => {
    const patch = redraftPatch({ ...base, kept_existing_draft: true, draft_quality: clean, hold_reasons: ["needs_contact"] });
    expect(patch).not.toHaveProperty("draft_quality");
    expect(patch).not.toHaveProperty("hold_reasons");
    expect(patch).not.toHaveProperty("draft_failure");
  });
  it("leaves the check alone when the server sent none", () => {
    expect(redraftPatch(base)).not.toHaveProperty("draft_quality");
  });
});
