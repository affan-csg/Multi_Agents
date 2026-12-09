import { describe, expect, it } from "vitest";
import { acceptedDepthValue, candidateText, describeGap } from "./fieldGaps";

describe("describeGap", () => {
  it("shows a value that was found but not yet verified, and says so", () => {
    const gap = describeGap({
      status: "found_but_rejected",
      candidate: { value: { city: "Atlanta", state: "GA" }, reason_code: "grounding_unavailable" },
    });
    expect(gap.kind).toBe("candidate");
    expect(gap.text).toBe("Atlanta, GA");
    expect(gap.label).toBe("Found, not yet verified");
  });

  it("keeps a value refused on its merits visible but labels it differently", () => {
    const gap = describeGap({
      status: "found_but_rejected",
      candidate: { value: "$100M valuation", reason_code: "financial_concept_mismatch" },
    });
    expect(gap.kind).toBe("refused");
    expect(gap.text).toBe("$100M valuation");
  });

  it("tells a provider failure from a search that found nothing", () => {
    expect(describeGap({ status: "not_returned" }).kind).toBe("provider_failed");
    expect(describeGap({ status: "searched_but_not_found" }).kind).toBe("not_found");
    expect(describeGap({ status: "not_searched" }).kind).toBe("not_researched");
  });

  it("falls back to needs-review when a rejected field kept no value", () => {
    const gap = describeGap({ status: "found_but_rejected" });
    expect(gap.text).toBeNull();
    expect(gap.label).toBe("Needs review");
  });
});

describe("candidateText", () => {
  it("renders people, lists and nested values readably", () => {
    expect(candidateText([{ name: "Jane Doe", title: "CEO" }, { name: "Sam Roe" }])).toBe("Jane Doe (CEO), Sam Roe");
    expect(candidateText(["AWS", "Kubernetes"])).toBe("AWS, Kubernetes");
    expect(candidateText(null)).toBeNull();
  });
});

describe("acceptedDepthValue", () => {
  it("uses an accepted depth field when the headline field is empty", () => {
    const outcomes = {
      arr: { status: "found_but_rejected" },
      total_funding: { status: "accepted_and_mapped", value: "$150M" },
    };
    expect(acceptedDepthValue(outcomes, ["arr", "total_funding"])).toEqual({ name: "total_funding", text: "$150M" });
    expect(acceptedDepthValue(outcomes, ["arr"])).toBeNull();
  });
});
