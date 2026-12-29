import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
// The API client reads the page's address when it loads: give it one before importing it.
vi.hoisted(() => {
  vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
});

const { researchApi } = await import("./agents/research");
const { LimitedResearch } = await import("./pages/research/LimitedResearch");

const html = (outcomes: Record<string, unknown>) =>
  renderToStaticMarkup(<LimitedResearch runId="r" domain="a.com" outcomes={outcomes} />);

describe("limited research", () => {
  it("shows nothing for a company researched in full", () => {
    expect(html({})).toBe("");
    expect(html({ _jobs_first: { limited: false } })).toBe("");
  });

  it("says why a company is limited and offers to research it", () => {
    const page = html({ _jobs_first: { limited: true, label: "Limited research: no job source was found" } });
    expect(page).toContain("no job source was found");
    expect(page).toContain("Research fully");
  });

  it("asks for one company's full research with an idempotency key", async () => {
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ job_id: "j", run_id: "r" }) });
    vi.stubGlobal("fetch", fetch);
    await researchApi.researchFully("r", "a.com", "k1");
    const [url, init] = fetch.mock.calls[0];
    expect(url).toContain("/runs/r/companies/a.com/research-full");
    expect(init.method).toBe("POST");
    expect(init.headers["Idempotency-Key"]).toBe("k1");
  });
});
