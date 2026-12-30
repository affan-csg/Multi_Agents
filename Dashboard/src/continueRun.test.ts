import { describe, expect, it } from "vitest";
import type { AdvancePlan } from "./agents/research";
import { canContinue, limitValue, outsideNotice, planSummary, showContinue } from "./continueRun";

const plan = (over: Partial<AdvancePlan> = {}): AdvancePlan => ({
  run_id: "r", original_tiers: "ABC", recorded: false, tiers: "ABC", limit: null, unresearched: 0,
  available: { A: 1, B: 1, C: 1 }, needs_tiers: false, to_qualify: 1, max_hunter_searches: 3,
  hunter: { monthly_limit: 25, used_this_month: 0, remaining: 25 },
  companies: [{ domain: "a.com", name: "A", tier: "C", score: 40, qualified: false, has_contact: false }],
  ...over,
});

describe("continuing a run", () => {
  it("is offered when something can be selected, or a selection may be unfinished", () => {
    const run = { run_id: "r", original_tiers: null, recorded: false, selected: 0, available: { A: 0, B: 1, C: 0 } };
    expect(showContinue(run)).toBe(true);
    expect(showContinue({ ...run, available: { A: 0, B: 0, C: 0 } })).toBe(false);
    expect(showContinue({ ...run, recorded: true, selected: 3 })).toBe(true);
    expect(showContinue({ ...run, recorded: true, selected: 0 })).toBe(false);
  });

  it("reads the limit: empty is no limit, anything but a positive whole number is refused", () => {
    expect(limitValue("")).toBeUndefined();
    expect(limitValue("5")).toBe(5);
    for (const bad of ["0", "-1", "2.5", "x"]) expect(limitValue(bad)).toBeNull();
  });

  it("cannot start without tiers or without a company", () => {
    expect(canContinue(plan())).toBe(true);
    expect(canContinue(plan({ companies: [] }))).toBe(false);
    expect(canContinue(plan({ needs_tiers: true }))).toBe(false);
    expect(canContinue(undefined)).toBe(false);
  });

  it("names the companies left out for where they are", () => {
    const run = { run_id: "r", original_tiers: null, recorded: true, selected: 8, available: { A: 0, B: 6, C: 2 } };
    expect(outsideNotice(run)).toBeNull();                                   // an older server
    expect(outsideNotice({ ...run, outside_region: [] })).toBeNull();
    expect(outsideNotice({ ...run, outside_region: [{ domain: "far.example", tier: "B", reason: "headquartered in Florida" }] }))
      .toBe("1 Tier A/B/C company was scored but cannot be selected in this run: far.example (headquartered in Florida).");
  });

  it("says what it will do", () => {
    expect(planSummary(plan())).toBe("1 company, 1 to qualify, up to 3 Hunter searches (25 left this month).");
  });
});
