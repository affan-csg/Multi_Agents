import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi, afterEach } from "vitest";
import { deleteCompanyMessage, deleteErrorMessage } from "./deleteCompany";
import { Companies } from "./pages/research/Companies";
import type { ScoredCompany } from "./agents/research";

const row = {
  domain: "acme.com", name: "Acme", industry: "Software", run_id: "A", score: 80, tier: "A",
  metrics: {}, dimensions: {}, explanation: [], scored_at: "2026-12-01T00:00:00Z",
  ats_provider: null, hiring_signal: null,
} as unknown as ScoredCompany;

describe("delete company", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("puts a delete button beside the save button of each company", () => {
    const html = renderToStaticMarkup(
      <Companies rows={[row]} loading={false} hasRun filter={{}} selectedDomain={null}
        savedDomains={new Set()} onFilterChange={() => {}} onSelect={() => {}}
        onToggleSave={() => {}} onDelete={() => {}} onNewRun={() => {}} />,
    );
    expect(html).toMatch(/aria-label="Save company".*?aria-label="Delete Acme"/s);
  });

  it("no longer claims Outreach records are untouched", () => {
    const text = deleteCompanyMessage("Acme", "acme.com");
    expect(text).toContain("Acme (acme.com)");
    expect(text).toContain("discover it again");
    expect(text).toContain("cannot be undone");
    expect(text).not.toMatch(/not removed|is not removed|unaffected/i);
    expect(text).toContain("Research and Outreach");
  });

  it("shows the server's reason for a refusal", () => {
    expect(deleteErrorMessage(new Error('409 Conflict: {"detail":"acme.com is on the list."}')))
      .toBe("acme.com is on the list.");
    expect(deleteErrorMessage(new Error("Failed to fetch"))).toBe("Failed to fetch");
    expect(deleteErrorMessage(new Error("502 Bad Gateway: {oops"))).toBe("502 Bad Gateway: {oops");
  });

  it("calls DELETE on the company's own route", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ status: "ok" })));
    // The API client reads the page's address and stored login as it loads.
    vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
    vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => {}, removeItem: () => {} });
    vi.stubGlobal("fetch", fetchMock);
    const { researchApi } = await import("./agents/research");
    await researchApi.deleteCompany("acme.com");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url.endsWith("/companies/acme.com")).toBe(true);
    expect(init.method).toBe("DELETE");
    await researchApi.deleteCompany("acme.com", { confirmEngaged: true });
    expect((fetchMock.mock.calls[1] as unknown as [string])[0].endsWith("/companies/acme.com?confirm_engaged=true")).toBe(true);
    await researchApi.companyDeletePlan("acme.com");
    const [planUrl, planInit] = fetchMock.mock.calls[2] as unknown as [string, RequestInit | undefined];
    expect(planUrl.endsWith("/companies/acme.com/delete-plan")).toBe(true);
    expect(planInit?.method ?? "GET").toBe("GET");
  });
});
