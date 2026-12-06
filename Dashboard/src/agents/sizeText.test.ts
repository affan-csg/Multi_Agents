import { describe, expect, it } from "vitest";
import { sizeText } from "./size";
import type { ProvenanceValue } from "./research";

const pv = (value: number, range?: ProvenanceValue<number>["range"]): ProvenanceValue<number> => ({
  value, source: "s", range,
});

describe("sizeText", () => {
  it("shows a stated band as a band, never as the bound alone", () => {
    expect(sizeText(pv(500, { min: 500, max: 999 }))).toBe("500–999");
    expect(sizeText(pv(1000, { min: 1000, max: null }))).toBe("1,000+");
  });
  it("shows a plain number as a number", () => {
    expect(sizeText(pv(1395))).toBe("1,395");
    expect(sizeText(null)).toBe("");
  });
});
