import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { describeDiscoverResult } from "../discoverResult";
import { HandoffStatus, ReviewContactList, withheldContactsMessage } from "./HandoffStatus";

describe("HandoffStatus", () => {
  it("lists every reason a company is held", () => {
    const html = renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: false, reasons: [
      { code: "research_coverage_low", detail: "6 of 12 core facts are verified" },
      { code: "not_scored_in_run", detail: "this run did not score the company" },
    ] } }} />);
    expect(html).toContain("Not ready for Outreach");
    expect(html).toContain("Research incomplete");
    expect(html).toContain("6 of 12 core facts are verified");
    expect(html).toContain("Not scored in this run");
  });

  it("shows nothing for a ready company or an older response", () => {
    expect(renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: true, reasons: [] } }} />)).toBe("");
    expect(renderToStaticMarkup(<HandoffStatus detail={{}} />)).toBe("");
  });

  it("explains withheld contacts instead of reporting none", () => {
    const message = withheldContactsMessage({ handoff_blocked: { reason: "score_lineage_missing", contacts_withheld: 3 } });
    expect(message).toContain("3 stored contacts are withheld");
    expect(withheldContactsMessage({})).toBeNull();
  });

  it("does not offer a rescore for contacts held for other reasons", () => {
    const message = withheldContactsMessage({ handoff_blocked: { reason: "research_evidence_weak", contacts_withheld: 1 } });
    expect(message).toContain("1 stored contact is withheld from Outreach");
    expect(message).toContain("held for review");
    expect(message).not.toContain("rescore");
  });

  it("lists held contacts as review only, with no send link", () => {
    const html = renderToStaticMarkup(<ReviewContactList review={{ review_contacts: [{
      email: "pat@matched.example", first_name: "Pat", last_name: "Lee", position: "Head of Talent",
      seniority: null, confidence: 90, verification: null, linkedin_url: null,
    }] }} />);
    expect(html).toContain("Review only");
    expect(html).toContain("pat@matched.example");
    expect(html).not.toContain("mailto:");
  });

  it("reports held and unrecorded companies in the run summary", () => {
    const result = describeDiscoverResult({
      discovered: 2, scored: 2, lineage_missing: 1,
      held_for_review: { "acme.example": [{ code: "research_evidence_weak", detail: "weak" }] },
    });
    expect(result.message).toContain("1 held for review before qualification: acme.example");
    expect(result.message).toContain("1 score(s) saved without a recorded input snapshot");
  });
});
