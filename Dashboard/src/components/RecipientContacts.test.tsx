import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ItemContact, ItemContacts } from "../agents/outreach";
import { HOLD_EXPLANATION, HOLD_LABEL, RECIPIENT_REASONS, holdSummary } from "../recipientHold";
import { ContactList, verificationLabel } from "./RecipientContacts";

function contact(over: Partial<ItemContact>): ItemContact {
  return {
    name: "Pat Lee", first_name: "Pat", position: "Senior Recruiter", email: "pat@acme.example", verification: "valid",
    linkedin_url: null, seniority: "senior", department: "hr", confidence: 90, source: "hunter", found_at: "2026-12-17T16:14:30Z",
    usable: true, send_ready: true, relevance: 70, category: "senior_recruiter", suitable: true,
    why: "Senior recruiter: hands-on owner of hiring (Senior Recruiter); Hunter confirmed this address",
    recommended: false, current: false, ...over,
  };
}

const data: ItemContacts = {
  item_id: "i1", domain: "acme.example", stage: "needs_review", research_run_id: "run-1",
  current_email: "comp@acme.example", recommended_email: "pat@acme.example", can_change: true, chosen_by_person: false,
  any_suitable: true,
  contacts: [
    contact({ recommended: true, linkedin_url: "https://www.linkedin.com/in/pat-lee" }),
    contact({ name: "Cy Roe", position: "Vice President, Compensation and Benefits", email: "comp@acme.example",
      verification: "accept_all", suitable: false, current: true, send_ready: false, relevance: 5,
      why: "HR specialty with no part in recruiting partnerships; accept-all address: a person must approve it before it is sent" }),
    contact({ name: "Dee Dead", email: "dead@acme.example", verification: "invalid", usable: false, send_ready: false }),
  ],
};

describe("Change recipient list", () => {
  const html = renderToStaticMarkup(<ContactList data={data} picked={null} onPick={() => {}} />);

  it("shows name, title, email, verification, source, LinkedIn and why for every contact", () => {
    for (const text of ["Pat Lee", "Senior Recruiter", "pat@acme.example", "Verified", "Source: hunter", "found 2026-12-17",
      "LinkedIn", "Hunter confirmed this address", "Cy Roe", "comp@acme.example", "Accept-all"]) {
      expect(html).toContain(text);
    }
    expect(html).toContain('href="https://www.linkedin.com/in/pat-lee"');
  });

  it("marks the current and the recommended recipient and warns about an unrelated role", () => {
    expect(html).toContain("Recommended");
    expect(html).toContain("Current");
    expect(html).toContain("Not a recruiting role");
  });

  it("cannot select the current recipient or an address that cannot be used", () => {
    const disabled = html.match(/<button[^>]*disabled=""[^>]*>[^<]*</g) ?? [];
    expect(disabled.length).toBe(2);
    expect(html).toContain("Invalid");
  });

  it("offers nothing to select once the item has been sent", () => {
    const sent = renderToStaticMarkup(<ContactList data={{ ...data, can_change: false }} picked={null} onPick={() => {}} />);
    expect((sent.match(/disabled=""/g) ?? []).length).toBe(3);
  });
});

describe("verification labels never overstate an address", () => {
  it.each([
    ["valid", "Verified"], ["accept_all", "Accept-all"], ["accept-all", "Accept-all"], ["unknown", "Unconfirmed"],
    [null, "Unconfirmed"], ["invalid", "Invalid"], ["disposable", "Disposable"],
  ])("%s reads as %s", (verification, label) => {
    expect(verificationLabel(verification as string | null).label).toBe(label);
  });
});

describe("the unsuitable-recipient hold", () => {
  it("is named, explained and counted like every other recipient problem", () => {
    expect(HOLD_LABEL.unsuitable_recipient).toBe("Not a recruiting contact");
    expect(HOLD_EXPLANATION.unsuitable_recipient).toContain("no part in recruiting");
    expect(RECIPIENT_REASONS).toContain("unsuitable_recipient");
    expect(holdSummary([
      { stage: "needs_review", hold_reasons: ["unsuitable_recipient", "accept_all_recipient"] },
      { stage: "needs_review", hold_reasons: ["weak_research"] },
    ])).toBe("2 prospects need review: 1 accept-all email, 1 not a recruiting contact, 1 weak research");
  });
});
