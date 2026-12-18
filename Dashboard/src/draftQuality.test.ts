import { describe, expect, it } from "vitest";
import {
  QUALITY_FOOTNOTE, qualityChip, qualityLines, qualitySummary, reviseNotice, type DraftQuality,
} from "./draftQuality";
import { cardPatch } from "./draftEdit";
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
