import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { contactFormProblem, contactOrigin, historyLine, needsContact } from "./manualContact";
import { HOLD_EXPLANATION, HOLD_LABEL, holdSummary } from "./recipientHold";
import type { OutreachItem } from "./agents/outreach";

const GOOD = { name: "Jordan Rivera", position: "Head of Talent", email: "jordan@acme.example", linkedin_url: "" };

const item = (over: Partial<OutreachItem> = {}): OutreachItem => ({
  item_id: "i1", campaign_id: "c1", research_domain: "acme.example", stage: "needs_review", channel: "email",
  subject: "A generated subject", body: "Hi there,\n\na generated body", personalized_from: "pain_summary", to_email: null,
  provider_message_id: null, error: null, scheduled_at: null, created_at: null, sent_at: null, stage_updated_at: null,
  recipient: null, recipient_status: "missing", hold_reasons: ["needs_contact"], ...over,
});

describe("the contact form", () => {
  it("accepts a full contact, and LinkedIn is optional", () => {
    expect(contactFormProblem(GOOD)).toBeNull();
    expect(contactFormProblem({ ...GOOD, linkedin_url: "https://www.linkedin.com/in/jordan" })).toBeNull();
  });

  it("says what is missing or wrong, never marks anything valid", () => {
    expect(contactFormProblem({ ...GOOD, name: " " })).toMatch(/full name/);
    expect(contactFormProblem({ ...GOOD, position: "" })).toMatch(/job title/);
    expect(contactFormProblem({ ...GOOD, email: "" })).toMatch(/work email/);
    expect(contactFormProblem({ ...GOOD, email: "jordan@acme" })).toMatch(/email address/);
    expect(contactFormProblem({ ...GOOD, email: "jordan acme@x.com" })).toMatch(/email address/);
    expect(contactFormProblem({ ...GOOD, linkedin_url: "https://example.com/in/x" })).toMatch(/linkedin\.com/);
  });
});

describe("which cards offer Add Contact & Write Email", () => {
  it("only a Manual Review card with nobody to write to", () => {
    expect(needsContact(item())).toBe(true);
    expect(needsContact(item({ recipient_status: undefined, hold_reasons: ["needs_contact", "weak_research"] }))).toBe(true);
    expect(needsContact(item({ recipient_status: "unverified", hold_reasons: ["unknown_recipient"] }))).toBe(false);
    expect(needsContact(item({ recipient_status: "valid", hold_reasons: [] }))).toBe(false);
    expect(needsContact(item({ stage: "pending", recipient_status: "missing" }))).toBe(false);
    expect(needsContact(item({ stage: "sent", recipient_status: "missing" }))).toBe(false);
  });

  it("the status is called Contact needed, and its explanation points at the new action", () => {
    expect(HOLD_LABEL.needs_contact).toBe("Contact needed");
    expect(HOLD_EXPLANATION.needs_contact).toMatch(/Add contact & write email/);
    expect(HOLD_EXPLANATION.needs_contact).toMatch(/cannot be approved or sent/);
    expect(holdSummary([{ stage: "needs_review", hold_reasons: ["needs_contact"] }])).toBe("1 prospect needs review: 1 contact needed");
  });
});

function stubBrowser(fetchMock?: ReturnType<typeof vi.fn>) {
  vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
  vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => {}, removeItem: () => {} });
  if (fetchMock) vi.stubGlobal("fetch", fetchMock);
}

describe("the Add Contact & Write Email dialog", () => {
  let html = "";
  beforeAll(async () => {
    stubBrowser();                                  // the API client reads the page address when it is first loaded
    const { AddContactModal } = await import("./components/AddContactModal");
    html = renderToStaticMarkup(<AddContactModal item={item()} companyName="Acme" onClose={() => {}} onSaved={() => {}} />);
  });

  it("has the contact fields, and the email fields", () => {
    for (const label of ["Full name", "Job title", "Work email", "LinkedIn profile URL", "Source", "Notes", "Subject", "Email body"]) {
      expect(html).toContain(`aria-label="${label}"`);
    }
    expect(html).toContain("LinkedIn profile URL (optional)");       // only LinkedIn is optional
  });

  it("says the address is unverified and that nothing is approved or sent", () => {
    expect(html).toMatch(/unverified/);
    expect(html).toMatch(/Nothing is approved or sent/);
    expect(html).toMatch(/Manual Review/);
    expect(html).not.toMatch(/Approve/);
  });

  it("starts from the draft the card already holds, which can be cleared to write your own", () => {
    expect(html).toContain("A generated subject");
    expect(html).toContain("a generated body");
    expect(html).toContain("Clear and start blank");
  });

  it("offers nothing to save until something has been typed", () => {
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>Save email<\/button>/);
  });
});

describe("the request the dialog sends", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts the contact and the email to the item, and nothing else", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ item_id: "i1", stage: "needs_review", unverified: true })));
    stubBrowser(fetchMock);
    const { outreachApi } = await import("./agents/outreach");
    const result = await outreachApi.addManualContact("i1", { ...GOOD, subject: "S", body: "B" });
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit | undefined][];
    expect(calls).toHaveLength(1);
    expect(calls[0][0]).toMatch(/\/items\/i1\/contact$/);
    expect(calls[0][1]?.method).toBe("POST");
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ ...GOOD, subject: "S", body: "B" });
    expect(result.stage).toBe("needs_review");
    expect(calls.some(([url]) => /approve|send/.test(url))).toBe(false);
  });
});

describe("the contact manager", () => {
  const contact = {
    name: "Jordan Rivera", first_name: "Jordan", position: "Head of Talent", email: "jordan@acme.example", verification: null,
    linkedin_url: null, seniority: null, department: null, confidence: null, source: "manual", found_at: null, usable: true,
    send_ready: false, relevance: 100, category: "talent_leader", suitable: true, why: "Leads talent acquisition",
    recommended: false, current: false, manual: true, source_detail: "company site", notes: "prefers short notes",
    default: true,
  };

  it("says where a contact came from", () => {
    expect(contactOrigin(contact)).toBe("Added by hand · company site");
    expect(contactOrigin({ manual: true })).toBe("Added by hand");
    expect(contactOrigin({ manual: false, source: "hunter_email_finder" })).toBe("Found by Research (hunter email finder)");
  });

  it("describes every kind of change in the history in plain words", () => {
    expect(historyLine({ kind: "contact_added", email: "a@x.com", by: "user" })).toBe("Added a@x.com");
    expect(historyLine({ kind: "default_changed", email: "b@x.com", previous_email: "a@x.com", by: "user" }))
      .toBe("Company default changed to b@x.com (was a@x.com)");
    expect(historyLine({ kind: "recipient_changed", email: "b@x.com", previous_email: "a@x.com", by: "user" }))
      .toBe("Email recipient changed to b@x.com (was a@x.com)");
  });

  it("opens with a loading state and the promise that nothing is approved or sent", async () => {
    stubBrowser();
    const { ContactManagerModal } = await import("./components/ContactManagerModal");
    const html = renderToStaticMarkup(
      <ContactManagerModal domain="acme.example" companyName="Acme" item={item()} onClose={() => {}} />);
    expect(html).toContain("Contacts · Acme");
    expect(html).toContain("Loading contacts");
    expect(html).toMatch(/Nothing is approved or sent/);
    expect(html).toMatch(/unverified/);
    expect(html).toMatch(/each campaign email keeps its own recipient/);
  });

  it("is reachable from the Prospects table, one button per company", async () => {
    stubBrowser();
    const { ProspectsTable } = await import("./components/ProspectsTable");
    const row = { research_domain: "acme.example", name: "Acme", tier: "B", score: 68.6, contact_email: null, research_run_ids: [],
                  raw_prospect: {}, research_run_id: "r1" } as never;
    const withManager = renderToStaticMarkup(<ProspectsTable prospects={[row]} loading={false} runLabels={new Map()}
      sorting={[]} onSortingChange={() => {}} onDelete={() => {}} onContacts={() => {}} />);
    expect(withManager).toContain('aria-label="Contacts for Acme"');
    expect(withManager).toContain("Contact needed");
    const without = renderToStaticMarkup(<ProspectsTable prospects={[row]} loading={false} runLabels={new Map()}
      sorting={[]} onSortingChange={() => {}} onDelete={() => {}} />);
    expect(without).not.toContain("Contacts for");
  });

  it("talks to the company's own routes and nothing that approves or sends", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ contacts: [], changed: true })));
    stubBrowser(fetchMock);
    const { outreachApi } = await import("./agents/outreach");
    await outreachApi.prospectContacts("acme.example");
    await outreachApi.prospectContacts("acme.example", "item 1");
    await outreachApi.addProspectContact("acme.example", { name: "A B", position: "VP", email: "a@acme.example", make_default: true });
    await outreachApi.setDefaultContact("acme.example", "a@acme.example");
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit | undefined][];
    expect(calls[0][0]).toMatch(/\/prospects\/acme\.example\/contacts$/);
    expect(calls[1][0]).toMatch(/\/prospects\/acme\.example\/contacts\?item_id=item%201$/);
    expect(calls[2][0]).toMatch(/\/prospects\/acme\.example\/contacts$/);
    expect(calls[2][1]?.method).toBe("POST");
    expect(JSON.parse(String(calls[2][1]?.body))).toMatchObject({ email: "a@acme.example", make_default: true });
    expect(calls[3][0]).toMatch(/\/prospects\/acme\.example\/default-contact$/);
    expect(JSON.parse(String(calls[3][1]?.body))).toEqual({ email: "a@acme.example" });
    expect(calls.some(([url]) => /approve|send|stage/.test(url))).toBe(false);
  });
});
