import { beforeAll, describe, expect, it, vi } from "vitest";

// The dossier module reaches the API client, which reads `window` when it is loaded. The unit
// tests run in Node, so give it the one property it needs before the module is imported.
let coverageSummary: typeof import("./ResearchDossier").coverageSummary;
beforeAll(async () => {
  vi.stubGlobal("window", { location: { href: "http://localhost/" } });
  ({ coverageSummary } = await import("./ResearchDossier"));
});

const none = { considered: 0, verified: 0, unavailable: 0, not_applicable: 0, conflicting: 0 };

describe("coverageSummary", () => {
  it("counts what was found and what was not", () => {
    expect(coverageSummary({ ...none, considered: 3, verified: 2, unavailable: 1 })).toBe("2 verified · 1 not found");
  });

  it("mentions conflicts only when there are some", () => {
    expect(coverageSummary({ ...none, considered: 1, verified: 1, conflicting: 1 }))
      .toBe("1 verified · 0 not found · 1 conflicting");
  });
});
