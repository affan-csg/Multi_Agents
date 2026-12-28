import { describe, expect, it } from "vitest";
import { acceptedDepthValue, candidateText, describeField } from "./fieldGaps";

describe("describeField", () => {
  it("never calls a value that was not accepted Verified", () => {
    for (const reason_code of ["grounding_unavailable", "financial_concept_mismatch", "conflicting_claims"]) {
      expect(describeField({
        status: "found_but_rejected",
        candidate: { value: { city: "Atlanta", state: "GA" }, reason_code },
      }, true)).toEqual({ label: "Unverified", text: "Atlanta, GA" });
    }
  });

  it("calls a stored value Verified only when its evidence supports it", () => {
    expect(describeField({ status: "accepted_and_mapped" }, true).label).toBe("Verified");
    expect(describeField({ status: "carried_forward" }, true).label).toBe("Verified");
    expect(describeField({ status: "accepted_and_mapped" }).label).toBe("Unverified");
    expect(describeField({ status: "discovery_hint_unverified", discovery_hint: "Fintech" }))
      .toEqual({ label: "Unverified", text: "Fintech" });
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
