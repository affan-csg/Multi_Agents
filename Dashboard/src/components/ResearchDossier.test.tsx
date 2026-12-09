import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import type { ResearchCandidate } from "../agents/research";

// The dossier module reaches the API client, which reads `window` when it is loaded. The unit
// tests run in Node, so give it the one property it needs before the module is imported.
let CandidateBlock: typeof import("./ResearchDossier").CandidateBlock;
let coverageSummary: typeof import("./ResearchDossier").coverageSummary;
beforeAll(async () => {
  vi.stubGlobal("window", { location: { href: "http://localhost/" } });
  ({ CandidateBlock, coverageSummary } = await import("./ResearchDossier"));
});

const none = { considered: 0, verified: 0, carried: 0, rejected: 0, unavailable: 0, not_applicable: 0, conflicting: 0 };

describe("coverageSummary", () => {
  it("counts model-reported facts on their own and never as verified", () => {
    const text = coverageSummary({ ...none, considered: 2, model_reported: 2 });
    expect(text).toBe("0 verified · 2 reported by the model, not verified · 0 carried · 0 not found");
  });

  it("keeps verified and model-reported counts separate", () => {
    const text = coverageSummary({ ...none, considered: 4, verified: 2, page_verified: 1, model_reported: 1, unavailable: 1 });
    expect(text).toBe("2 verified (1 on the source page) · 1 reported by the model, not verified · 0 carried · 1 not found");
  });

  it("says nothing about the model when it reported nothing", () => {
    expect(coverageSummary({ ...none, considered: 1, verified: 1 })).toBe("1 verified · 0 carried · 0 not found");
  });
});

const first: ResearchCandidate = {
  value: { city: "Atlanta" },
  display: "Atlanta, GA",
  source_url: "https://www.acme.com/contact",
  reason_code: "grounding_unavailable",
  reason: "provider grounding support was unavailable",
  page_check: "unavailable",
};

describe("CandidateBlock", () => {
  it("shows the first answer, then the second search and its answer beside it", () => {
    const html = renderToStaticMarkup(
      <CandidateBlock
        candidate={{
          ...first,
          reground: {
            result: "still_ungrounded",
            answers: [{ display: "Dallas, TX", source_url: "https://b.example/hq" }],
          },
        }}
      />,
    );
    expect(html).toContain("Atlanta, GA");
    expect(html).toContain("Not used in scoring or hand-off.");
    expect(html).toContain("asked again independently; the second answer was also not tied to a source");
    expect(html).toContain("Second answer (also unverified): Dallas, TX");
    expect(html).toContain("https://b.example/hq");
  });

  it("says nothing about a second search when there was none", () => {
    const html = renderToStaticMarkup(<CandidateBlock candidate={first} />);
    expect(html).not.toContain("Second search");
    expect(html).not.toContain("Second answer");
  });
});
