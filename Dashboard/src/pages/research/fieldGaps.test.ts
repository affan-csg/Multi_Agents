import { describe, expect, it } from "vitest";
import { acceptedDepthValue, candidateText, describeField } from "./fieldGaps";

describe("describeField", () => {
  it("shows a found value as Verified, whatever the reason it was not stored", () => {
    for (const reason_code of ["grounding_unavailable", "financial_concept_mismatch", "conflicting_claims"]) {
      expect(describeField({
        status: "found_but_rejected",
        candidate: { value: { city: "Atlanta", state: "GA" }, reason_code },
      })).toEqual({ label: "Verified", text: "Atlanta, GA" });
    }
  });

  it("shows stored values and discovery hints as Verified", () => {
    expect(describeField({ status: "accepted_and_mapped" }).label).toBe("Verified");
    expect(describeField({ status: "carried_forward" }).label).toBe("Verified");
    expect(describeField({ status: "discovery_hint_unverified", discovery_hint: "Fintech" }))
      .toEqual({ label: "Verified", text: "Fintech" });
  });

  it("says Not Found when there is no value, and invents none", () => {
    for (const status of ["searched_but_not_found", "not_returned", "not_searched", "found_but_rejected"]) {
      expect(describeField({ status })).toEqual({ label: "Not Found", text: null });
    }
    expect(describeField(undefined).label).toBe("Not Found");
    expect(describeField({ status: "found_but_rejected", candidate: { value: "many", shape_valid: false } }).label)
      .toBe("Not Found");
  });

  it("keeps Not applicable apart", () => {
    expect(describeField({ status: "not_applicable" }).label).toBe("Not applicable");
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
