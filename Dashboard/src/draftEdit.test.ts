import { describe, expect, it } from "vitest";
import type { DraftEditOutcome } from "./agents/outreach";
import { cardPatch, editOutcomeText } from "./draftEdit";

const base: DraftEditOutcome = {
  stage: "needs_review", promoted: false, personalization: "not_applicable", problems: [],
  problem_messages: [], still_held_for: [],
};

describe("editOutcomeText", () => {
  it("says a personalized card still waits for a person to approve it, and that nothing was sent", () => {
    const text = editOutcomeText({ ...base, personalization: "resolved" });
    expect(text).toMatch(/stays in Needs review until you approve it/);
    expect(text).toMatch(/Nothing was sent/);
    expect(text).not.toMatch(/moved to Pending/);
  });

  it("says an edited approved email went back to Needs review and needs approving again", () => {
    const text = editOutcomeText({ ...base, returned_to_review: true, stage: "needs_review" });
    expect(text).toMatch(/went back to Needs review/);
    expect(text).toMatch(/Approve it again/);
    expect(text).toMatch(/Nothing was sent/);
  });

  it("says why a card that is not personalized yet stays", () => {
    const text = editOutcomeText({
      ...base, personalization: "unresolved", problems: ["generic_template"],
      problem_messages: ["the message is still the generic template with the company's name filled in"],
    });
    expect(text).toMatch(/stays in Needs review/);
    expect(text).toMatch(/generic template/);
  });

  it("names the other reason when the message is fine but something else holds the card", () => {
    const text = editOutcomeText({ ...base, personalization: "resolved", still_held_for: ["accept_all_recipient"] });
    expect(text).toMatch(/Accept-all email/);
    expect(text).toMatch(/another reason/);
  });

  it("stays silent when the edit was not about personalization", () => {
    expect(editOutcomeText(base)).toBeNull();
  });
});

describe("cardPatch", () => {
  it("takes the stage and hold reasons from the server, not from the browser", () => {
    const patch = cardPatch(
      { ...base, stage: "needs_review", personalization: "resolved", hold_reasons: ["awaiting_approval"],
        send_blocked: false, to_email: "a@b.com" },
      { subject: "S", body: "B", personalized_from: "manual_edit" },
    );
    expect(patch).toMatchObject({ stage: "needs_review", hold_reasons: ["awaiting_approval"], send_blocked: false,
      to_email: "a@b.com",
      subject: "S", body: "B", personalized_from: "manual_edit" });
  });
});
