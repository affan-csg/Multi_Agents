import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { AddProspectsReport, ImportJobResult } from "./agents/outreach";
import { AddableList } from "./components/AddableList";
import {
  CACHE_ONLY, NO_CAMPAIGN_CHOSEN, addSummary, addableNote, canStartImport, importCampaignId, importSummary,
} from "./addProspects";

const empty: AddProspectsReport = {
  campaign_id: "c1", campaign_name: "GA Outreach", added: [], awaiting_contact: [], already_in_campaign: [],
  engaged_elsewhere: [], not_eligible: [], not_imported: [],
};

describe("choosing where an import goes", () => {
  it("is never decided for the person: an import waits until a campaign (or cache only) is chosen", () => {
    expect(canStartImport("run-1", NO_CAMPAIGN_CHOSEN)).toBe(false);
    expect(canStartImport("run-1", CACHE_ONLY)).toBe(true);
    expect(canStartImport("run-1", "c1")).toBe(true);
    expect(canStartImport("", "c1")).toBe(false);
  });
  it("sends a campaign id only for a real campaign", () => {
    expect(importCampaignId("c1")).toBe("c1");
    expect(importCampaignId(CACHE_ONLY)).toBeUndefined();
    expect(importCampaignId(NO_CAMPAIGN_CHOSEN)).toBeUndefined();
  });
});

describe("addSummary", () => {
  it("says what was added, that it is in Manual Review and that nothing was approved or sent", () => {
    const s = addSummary({ ...empty, added: [{ domain: "a.com", name: "Acme" }, { domain: "b.com", name: "Beta" }], awaiting_contact: ["b.com"] });
    expect(s.tone).toBe("success");
    expect(s.lines[0]).toBe('Added 2 companies to "GA Outreach" in Manual Review: Acme, Beta. Nothing was approved or sent.');
    expect(s.lines[1]).toBe('1 card needs a contact before it can be approved ("Contact needed").');
  });
  it("reports every company that was not added, with the reason, and warns", () => {
    const s = addSummary({
      ...empty,
      added: [{ domain: "a.com", name: "Acme", other_campaigns: [{ campaign_id: "c2", campaign_name: "Q3", stage: "needs_review", engaged: false }] }],
      already_in_campaign: [{ domain: "b.com", name: "Beta", stage: "sent" }],
      engaged_elsewhere: [{ domain: "c.com", name: "Corp", other_campaigns: [{ campaign_id: "c3", campaign_name: "Q4 push", stage: "sent", engaged: true }] }],
      not_eligible: [{ domain: "d.com", name: "Delta", reason: "tier_not_qualified" }, { domain: "e.com", name: "Echo", reason: "not_advanced" }],
      not_imported: [{ domain: "f.com", name: "f.com" }],
    });
    const text = s.lines.join("\n");
    expect(s.tone).toBe("warning");
    expect(text).toContain('1 company already has a card in "GA Outreach" and was left exactly as it was: Beta.');
    expect(text).toContain("Also in other campaigns (each card has its own recipient and draft): Acme — Q3 (needs review).");
    expect(text).toContain("held back because another campaign already contacted it: Corp — Q4 push (sent).");
    expect(text).toContain("Delta (its tier is not qualified); Echo (Research did not select it for outreach)");
    expect(text).toContain("not in the prospect cache");
  });
  it("is neutral when there was nothing at all to do", () => {
    expect(addSummary(empty)).toEqual({ tone: "neutral", lines: ['Nothing to add to "GA Outreach".'] });
  });
});

describe("importSummary", () => {
  const run = "GA Outreach 17 Dec";
  it("says an import without a campaign made no card, and where to add them", () => {
    const s = importSummary(run, { imported: 2, domains: ["a.com", "b.com"] });
    expect(s.lines[0]).toBe('Imported 2 prospects from "GA Outreach 17 Dec".');
    expect(s.lines.join(" ")).toContain("no campaign card was made");
    expect(s.lines.join(" ")).toContain("Add prospects");
  });
  it("carries the campaign report of an import started with a campaign", () => {
    const result: ImportJobResult = { imported: 2, campaign: { ...empty, added: [{ domain: "a.com", name: "Acme" }, { domain: "b.com", name: "Beta" }] } };
    const s = importSummary(run, result);
    expect(s.tone).toBe("success");
    expect(s.lines.join(" ")).toContain('Added 2 companies to "GA Outreach" in Manual Review');
    expect(s.lines.join(" ")).not.toContain("no campaign card was made");
  });
  it("keeps the import and says so when adding to the campaign failed", () => {
    const s = importSummary(run, { imported: 2, campaign_error: "drafting broke" });
    expect(s.tone).toBe("warning");
    expect(s.lines.join(" ")).toContain("The prospects were imported, but they could not be added to the campaign: drafting broke");
  });
  it("still reports what Research held back", () => {
    const s = importSummary(run, { imported: 1, blocked_outside_top_n: [{ domain: "x.com" }, { domain: "y.com" }] });
    expect(s.tone).toBe("warning");
    expect(s.lines.join(" ")).toContain("2 companies outside this run's Top-N selection were not imported (x.com, y.com)");
  });
  it("says nothing was imported", () => {
    expect(importSummary(run, { imported: 0 }).lines[0]).toBe('No prospects imported from "GA Outreach 17 Dec".');
  });
});

describe("the Add prospects list", () => {
  const rows = [
    { domain: "new.com", name: "New Co", status: "addable" as const, tier: "A", score: 90, contact_email: "p@new.com" },
    { domain: "nocontact.com", name: "No Contact", status: "addable" as const, tier: "B", score: 70, contact_email: null },
    { domain: "here.com", name: "Here", status: "already_in_campaign" as const, stage: "needs_review" },
    { domain: "else.com", name: "Else", status: "addable" as const, contact_email: "e@else.com", engaged_elsewhere: false,
      other_campaigns: [{ campaign_id: "c2", campaign_name: "Q3", stage: "pending", engaged: false }] },
    { domain: "sent.com", name: "Sent", status: "addable" as const, contact_email: "e@sent.com", engaged_elsewhere: true,
      other_campaigns: [{ campaign_id: "c3", campaign_name: "Q4 push", stage: "sent", engaged: true }] },
    { domain: "c.com", name: "Tier C", status: "not_eligible" as const, reason: "tier_not_qualified" },
  ];
  const html = renderToStaticMarkup(<AddableList rows={rows} picked={new Set(["new.com"])} onToggle={() => {}} />);

  it("lets only an addable company be ticked, and says why the others cannot be", () => {
    expect(html.match(/type="checkbox"/g)).toHaveLength(6);
    expect(html.match(/disabled=""/g)).toHaveLength(2);          // already here, not eligible
    expect(html).toContain("Already has a card here (needs review)");
    expect(html).toContain("Also in Q3 (pending)");
    expect(html).toContain("Already contacted in Q4 push (sent) — tick it to add anyway");
    expect(html).toContain("its tier is not qualified");
    expect(html).toContain("No contact yet");
  });
  it("ticks what was picked", () => {
    expect(html.match(/checked=""/g)).toHaveLength(1);
  });
  it("notes", () => {
    expect(addableNote(rows[0])).toBe("");
    expect(addableNote(rows[1])).toContain("Contact needed");
  });
  it("explains an empty cache", () => {
    expect(renderToStaticMarkup(<AddableList rows={[]} picked={new Set()} onToggle={() => {}} />)).toContain("Import a research run");
  });
});
