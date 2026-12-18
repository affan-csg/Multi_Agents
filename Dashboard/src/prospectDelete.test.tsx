import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi, afterEach } from "vitest";
import {
  companyDeleteSummary, companyDeletedText, prospectDeleteSummary, prospectDeletedText,
} from "./deleteCompany";
import { DeleteConfirmModal } from "./components/DeleteConfirmModal";
import { ProspectsTable } from "./components/ProspectsTable";
import type { CompanyDeletePlan } from "./agents/research";
import type { ImportedProspect, ProspectDeletePlan } from "./agents/outreach";

const outreachPlan: ProspectDeletePlan = {
  domain: "acme.com", found: true, name: "Acme", items: 2, items_by_stage: { needs_review: 1, pending: 1 },
  engaged_items: 0, drafts: 3, messages: 0, events: 7, bookings_kept: 0,
  campaigns: [{ campaign_id: "c1", name: "GA outreach", items_removed: 2, items_left: 4 }],
};

const companyPlan = (over: Partial<CompanyDeletePlan> = {}): CompanyDeletePlan => ({
  domain: "acme.com", name: "Acme", refusal: null,
  research: { scores: 1, qualifications: 1, job_postings: 12, contacts: 10, saved_companies: 1, runs: 2 },
  outreach: { status: "ok", ...outreachPlan }, ...over,
});

describe("delete company confirmation", () => {
  it("lists what goes from Research and Outreach, and what stays", () => {
    const s = companyDeleteSummary("Acme", "acme.com", companyPlan());
    const removes = s.removes.join(" | ");
    expect(removes).toMatch(/research record/);
    expect(removes).toMatch(/12 job postings/);
    expect(removes).toMatch(/10 contacts/);
    expect(removes).toMatch(/saved-list entry/);
    expect(removes).toMatch(/Outreach prospect record/);
    expect(removes).toMatch(/2 campaign items \(1 needs review, 1 pending\), with their email drafts/);
    expect(removes).toMatch(/7 audit events/);
    expect(s.keeps.join(" | ")).toMatch(/history of past research/);
    expect(s.keeps.join(" | ")).toMatch(/"GA outreach" stays, with its 4 other items/);
    expect(s.blocked).toBeNull();
    expect(s.needsAcknowledgement).toBe(false);
    expect(s.intro).toMatch(/Research and Outreach/);
    expect(s.intro).not.toMatch(/not removed/);
  });

  it("waits for the plan and cannot be confirmed until it arrives", () => {
    const s = companyDeleteSummary("Acme", "acme.com", null);
    expect(s.loading).toBe(true);
    const html = renderToStaticMarkup(
      <DeleteConfirmModal title="Delete company?" summary={s} confirmLabel="Delete company" onConfirm={() => {}} onCancel={() => {}} />);
    expect(html).toContain("Checking what would be deleted");
    expect(html).toMatch(/<button[^>]*class="danger"[^>]*disabled/);
  });

  it("warns, and asks for acknowledgement, when emails were already sent or answered", () => {
    const plan = companyPlan({ outreach: { status: "ok", ...outreachPlan, engaged_items: 1,
      items_by_stage: { sent: 1, needs_review: 1 } } });
    const s = companyDeleteSummary("Acme", "acme.com", plan);
    expect(s.needsAcknowledgement).toBe(true);
    expect(s.warnings.join(" ")).toMatch(/1 campaign item already was sent or answered/);
    const html = renderToStaticMarkup(
      <DeleteConfirmModal title="Delete company?" summary={s} confirmLabel="Delete company" onConfirm={() => {}} onCancel={() => {}} />);
    expect(html).toContain('role="alert"');
    expect(html).toContain("1 sent");
  });

  it("blocks the delete when Outreach cannot be reached or the server would refuse", () => {
    const down = companyDeleteSummary("Acme", "acme.com", companyPlan({ outreach: { status: "unreachable", error: "timeout" } }));
    expect(down.blocked).toMatch(/Outreach can't be reached.*Nothing would be removed/);
    const refused = companyDeleteSummary("Acme", "acme.com", companyPlan({ refusal: "acme.com is on the do-not-contact list." }));
    expect(refused.blocked).toBe("acme.com is on the do-not-contact list.");
    const html = renderToStaticMarkup(
      <DeleteConfirmModal title="Delete company?" summary={refused} confirmLabel="Delete company" onConfirm={() => {}} onCancel={() => {}} />);
    expect(html).toContain("do-not-contact");
    expect(html).toMatch(/<button[^>]*class="danger"[^>]*disabled/);
  });

  it("an enabled confirm button has no disabled attribute, and shows a failed attempt's reason", () => {
    const s = companyDeleteSummary("Acme", "acme.com", companyPlan());
    const html = renderToStaticMarkup(
      <DeleteConfirmModal title="Delete company?" summary={s} confirmLabel="Delete company" error="Nothing was deleted: Outreach is down."
        onConfirm={() => {}} onCancel={() => {}} />);
    expect(html).toMatch(/<button type="button" class="danger">Delete company<\/button>/);
    expect(html).toContain("Nothing was deleted: Outreach is down.");
  });

  it("works for a standalone Research install and for a company Outreach never had", () => {
    const standalone = companyDeleteSummary("Acme", "acme.com", companyPlan({ outreach: { status: "not_configured" } }));
    expect(standalone.blocked).toBeNull();
    expect(standalone.removes.join(" ")).not.toMatch(/Outreach/);
    const none = companyDeleteSummary("Acme", "acme.com", companyPlan({
      outreach: { status: "ok", ...outreachPlan, found: false, items: 0, items_by_stage: {}, drafts: 0, events: 0, campaigns: [] } }));
    expect(none.keeps.join(" ")).toMatch(/never imported/);
  });

  it("reports what was removed and what a future run can do", () => {
    const text = companyDeletedText({
      status: "ok", domain: "acme.com", also_claimed_by: [],
      outreach: { status: "ok", found: true, prospects_removed: 1, items_removed: 2 } });
    expect(text).toMatch(/Removed from Outreach too \(2 campaign items\)/);
    expect(text).toMatch(/discover it again/);
    expect(companyDeletedText({ status: "ok", domain: "a.com", also_claimed_by: ["p.com"], outreach: { status: "not_configured" } }))
      .toMatch(/p\.com also lists a\.com/);
  });
});

describe("delete prospect confirmation", () => {
  it("says the Research record is not deleted and that the prospect may reappear after an import", () => {
    const s = prospectDeleteSummary("Acme", "acme.com", outreachPlan);
    expect(s.intro).toMatch(/from Outreach only/);
    expect(s.intro).toMatch(/Research record is NOT deleted/);
    expect(s.removes.join(" | ")).toMatch(/2 campaign items/);
    expect(s.keeps.join(" | ")).toMatch(/Research record \(research, scores and contacts\) is not deleted/);
    expect(s.keeps.join(" | ")).toMatch(/delete it from Research instead/);
    expect(s.warnings.join(" ")).toMatch(/may reappear after a future import/);
    const html = renderToStaticMarkup(
      <DeleteConfirmModal title="Delete prospect?" summary={s} confirmLabel="Delete prospect" onConfirm={() => {}} onCancel={() => {}} />);
    expect(html).toContain("Research record is NOT deleted");
    expect(html).toContain("may reappear after a future import");
    expect(html).toMatch(/role="alert"/);          // the reappearance warning is shown as a warning, not fine print
  });

  it("says the same while the plan is still loading, before anything can be confirmed", () => {
    const s = prospectDeleteSummary("Acme", "acme.com", null);
    expect(s.loading).toBe(true);
    expect(s.intro).toMatch(/Research record is NOT deleted/);
  });

  it("asks for acknowledgement for items already sent", () => {
    expect(prospectDeleteSummary("Acme", "acme.com", { ...outreachPlan, engaged_items: 2 }).needsAcknowledgement).toBe(true);
    expect(prospectDeleteSummary("Acme", "acme.com", outreachPlan).needsAcknowledgement).toBe(false);
  });

  it("describes the result", () => {
    expect(prospectDeletedText({ status: "ok", domain: "a.com", found: true, prospects_removed: 1, items_removed: 2,
      engaged_items_removed: 0, campaigns_touched: [], events_removed: 0, messages_removed: 0, drafts_removed: 0,
      followups_removed: 0 })).toMatch(/2 campaign items/);
    expect(prospectDeletedText({ status: "ok", domain: "a.com", found: false, prospects_removed: 0, items_removed: 0,
      engaged_items_removed: 0, campaigns_touched: [], events_removed: 0, messages_removed: 0, drafts_removed: 0,
      followups_removed: 0 })).toMatch(/already gone/);
  });
});

const prospect = (over: Partial<ImportedProspect> = {}): ImportedProspect => ({
  research_domain: "acme.com", research_run_id: "r1", research_run_ids: ["r1"], name: "Acme", tier: "A", score: 80,
  industry: "Software", region: null, description: "A very long company description that must not overlap anything",
  pain_summary: "hiring", recommended_angle: null, open_reqs: [], hiring_signal: null, qualification_failed: false,
  contact_email: "pat.lee@acme.com", contact_name: "Pat Lee", contact_position: "Senior Director, Talent Acquisition",
  contact_linkedin_url: null, imported_at: "2026-12-01T00:00:00Z",
  raw_prospect: { research_assessment: null },
  ...over,
} as unknown as ImportedProspect);

function table(rows: ImportedProspect[], onDelete = () => {}) {
  return renderToStaticMarkup(
    <ProspectsTable prospects={rows} loading={false} runLabels={new Map()} sorting={[]} onSortingChange={() => {}} onDelete={onDelete} />);
}

describe("prospects table", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("has a Delete button on every row, named for its company", () => {
    const html = table([prospect(), prospect({ research_domain: "beta.com", name: "Beta" })]);
    expect(html).toContain('aria-label="Delete Acme"');
    expect(html).toContain('aria-label="Delete Beta"');
    expect((html.match(/class="delete-btn"/g) ?? []).length).toBe(2);
  });

  it("falls back to the domain when a prospect has no name", () => {
    expect(table([prospect({ name: null })])).toContain('aria-label="Delete acme.com"');
  });

  it("gives name, role and address their own lines, so the contact can be read in full", () => {
    const html = table([prospect()]);
    expect(html).toMatch(/prospect-contact-name">Pat Lee</);
    expect(html).toMatch(/prospect-contact-role">Senior Director, Talent Acquisition</);
    expect(html).toMatch(/prospect-contact-email">pat\.lee@acme\.com</);
  });

  it("still says when there is no contact", () => {
    expect(table([prospect({ contact_email: null, contact_name: null })])).toContain("Contact needed");
  });

  it("marks every column so each can keep its own width, and the actions column is last", () => {
    const html = table([prospect()]);
    for (const col of ["company", "tier", "score", "industry", "assessment", "contact_name", "pain", "actions"]) {
      expect(html).toContain(`data-col="${col}"`);
    }
    expect(html.indexOf('data-col="contact_name"')).toBeLessThan(html.indexOf('data-col="actions"'));
    expect(html).toContain("data-table--prospects");
    expect(html).toContain("Pat Lee");
  });

  it("calls onDelete with the row's own prospect", () => {
    const calls: string[] = [];
    const rows = [prospect(), prospect({ research_domain: "beta.com", name: "Beta" })];
    // Find the handler the table was given by rendering through the exported column factory.
    return import("./components/ProspectsTable").then(({ makeColumns }) => {
      const cols = makeColumns(new Map(), (row) => calls.push(row.research_domain));
      const actions = cols.find((c) => c.id === "actions")!;
      expect(actions).toBeTruthy();
      type Button = { props: { onClick: () => void; "aria-label"?: string } };
      const cell = (actions as unknown as { cell: (i: { row: { original: ImportedProspect } }) => { props: { children: unknown } } })
        .cell({ row: { original: rows[1] } });
      const buttons = ([cell.props.children].flat().filter(Boolean) as Button[]);
      const del = buttons.find((b) => String(b.props["aria-label"]).startsWith("Delete"))!;
      expect(del).toBeTruthy();
      del.props.onClick();
      expect(calls).toEqual(["beta.com"]);
    });
  });

  it("the layout stylesheet wraps the pills and gives every column a width", async () => {
    // Read from disk: the test runner turns imported CSS into an empty module.
    const fsModule = "node:fs";
    const { readFileSync } = await import(/* @vite-ignore */ fsModule);
    const css: string = readFileSync(new URL("./App.css", import.meta.url), "utf8");
    expect(css).toMatch(/\.data-table--prospects \.assessment-state\s*\{[^}]*white-space:\s*normal/);
    for (const col of ["company", "assessment", "contact_name", "actions"]) {
      expect(css).toContain(`.data-table--prospects [data-col="${col}"]`);
    }
    expect(css).toMatch(/\.data-table--prospects\s*\{[^}]*min-width/);   // a narrow screen scrolls, never squeezes
  });
});

describe("prospect delete API", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("calls the prospect's own routes, with the acknowledgement only when given", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ status: "ok" })));
    vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
    vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => {}, removeItem: () => {} });
    vi.stubGlobal("fetch", fetchMock);
    const { outreachApi } = await import("./agents/outreach");
    await outreachApi.prospectDeletePlan("acme.com");
    await outreachApi.deleteProspect("acme.com");
    await outreachApi.deleteProspect("acme.com", { acknowledgeEngaged: true });
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit | undefined][];
    expect(calls[0][0].endsWith("/prospects/acme.com/delete-plan")).toBe(true);
    expect(calls[1][0].endsWith("/prospects/acme.com")).toBe(true);
    expect(calls[1][1]?.method).toBe("DELETE");
    expect(calls[2][0].endsWith("/prospects/acme.com?acknowledge_engaged=true")).toBe(true);
  });
});
