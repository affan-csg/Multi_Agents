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

  it("says a selection that could not be read is unknown, not 'Not ready' and not 'no selection'", () => {
    const html = renderToStaticMarkup(<HandoffStatus detail={{ handoff: {
      ready: false, selection: "unreadable", selection_error: "could not read the recorded selection of run r1",
      reasons: [{ code: "selection_unreadable", detail: "the run's recorded Top-N selection could not be read" }],
    } }} />);
    expect(html).toContain("Selection could not be read");
    expect(html).toContain("not the same as the run having no selection");
    expect(html).not.toContain("Not ready for Outreach");
    expect(html).not.toContain("Held for review");
    // a run that genuinely has none keeps the ordinary readiness reasons
    const none = renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: false, selection: "none", reasons: [
      { code: "no_contact_email", detail: "no contact with an email address" }] } }} />);
    expect(none).toContain("Not ready for Outreach");
    expect(none).not.toContain("could not be read");
    expect(withheldContactsMessage({ handoff_blocked: { reason: "selection_unreadable", contacts_withheld: 2 } }))
      .toContain("could not be read");
  });

  it("shows nothing for a ready company or an older response", () => {
    expect(renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: true, reasons: [] } }} />)).toBe("");
    expect(renderToStaticMarkup(<HandoffStatus detail={{}} />)).toBe("");
  });

  it("never says Not ready for a Tier A/B company that advances; its checks show as review notes", () => {
    const html = renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: true, reasons: [], advisories: [
      { code: "no_contact_email", detail: "no contact with an email address" },
      { code: "research_evidence_weak", detail: "only 33% of verified facts rest on authoritative sources" },
    ] } }} />);
    expect(html).not.toContain("Not ready for Outreach");
    expect(html).not.toContain("Held for review");
    expect(html).toContain("Review notes");
    expect(html).toContain("Evidence too weak");
    expect(html).toContain("Contact needed");
  });

  it("says a weak-research company's drafts wait for approval", () => {
    const html = renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: true, reasons: [], review_required: true, advisories: [
      { code: "research_evidence_weak", detail: "weak" },
    ] } }} />);
    expect(html).toContain("wait in Needs review until a person approves them");
    const noted = renderToStaticMarkup(<HandoffStatus detail={{ handoff: { ready: true, reasons: [], advisories: [
      { code: "no_contact_email", detail: "none" },
    ] } }} />);
    expect(noted).not.toContain("Needs review");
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

  it("reports Tier A/B companies that advanced with review notes", () => {
    const result = describeDiscoverResult({
      discovered: 2, scored: 2,
      advanced_with_notes: { "acme.example": [{ code: "research_evidence_weak", detail: "weak" }] },
    });
    expect(result.message).toContain("1 selected company advanced with review notes");
  });

  it("reports Tier A/B companies left beyond the Top N", () => {
    const result = describeDiscoverResult({
      discovered: 8, scored: 8, advanced_domains: ["a.example"], not_advanced_beyond_cap: ["b.example", "c.example"],
    });
    expect(result.message).toContain("2 Tier A/B beyond the Top N not advanced");
  });

  it("reports how many were selected, and who was left out for where they are", () => {
    const { message } = describeDiscoverResult({
      discovered: 40, scored: 40, tiers: { B: 3 }, advanced_domains: ["a.example", "b.example"], selected_tier_counts: { B: 1, C: 1 },
      held_for_review: { "far.example": [{ code: "out_of_region", detail: "headquartered in Florida" }] },
    });
    expect(message).toContain("2 companies selected for Outreach: 1 Tier B + 1 Tier C");
    expect(message).toContain("1 company scored but not selected because of location: far.example (headquartered in Florida)");
    expect(message).not.toContain("left out of qualification");
  });

  it("reports held and unrecorded companies in the run summary", () => {
    const result = describeDiscoverResult({
      discovered: 2, scored: 2, lineage_missing: 1,
      held_for_review: { "acme.example": [{ code: "research_evidence_weak", detail: "weak" }] },
    });
    expect(result.message).toContain("1 left out of qualification: acme.example");
    expect(result.message).toContain("1 score(s) saved without a recorded input snapshot");
  });
});
