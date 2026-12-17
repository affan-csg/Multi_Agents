import { describe, expect, it } from "vitest";
import type { RefillCandidate, RefillPlan } from "./agents/research";
import {
  budgetText, canConfirm, candidateCostText, confirmLabel, doneText, emptyPlacesText, maxSearches, overBudget,
  refillErrorMessage,
} from "./topNRefill";

const cand = (domain: string, contact: RefillCandidate["contact"], max: number): RefillCandidate => ({
  domain, name: domain, rank: 4, score: 90, tier: "A", contact, max_searches: max, note: "",
});

const plan = (candidates: RefillCandidate[], hunter: RefillPlan["hunter"]): RefillPlan => ({
  eligible: true, reason: null, open_slots: candidates.length, needs_contact: ["x.com"], added: [], pending: [],
  candidates, skipped: [], hunter,
});

const HUNTER = { monthly_limit: 25, used_this_month: 7, remaining: 18 };

describe("Top N refill wording and arithmetic", () => {
  it("says how many places are empty", () => {
    expect(emptyPlacesText({ needs_contact: ["a"], open_slots: 1, top_n: 3 })).toContain("1 selected company has no usable email");
    expect(emptyPlacesText({ needs_contact: ["a", "b"], open_slots: 2, top_n: 3 })).toContain("2 selected companies have no usable email");
  });

  it("prices a replacement with an email at no search and one without at its worst case", () => {
    expect(candidateCostText(cand("a.com", "has_email", 0))).toBe("Email already stored — no search");
    expect(candidateCostText(cand("b.com", "needs_search", 3))).toBe("Up to 3 Hunter searches");
  });

  it("adds up only the chosen companies", () => {
    const list = [cand("a.com", "has_email", 0), cand("b.com", "needs_search", 3), cand("c.com", "needs_search", 3)];
    expect(maxSearches(list, new Set(["a.com", "c.com"]))).toBe(3);
    expect(maxSearches(list, new Set())).toBe(0);
  });

  it("shows the month beside the cost, and says so when the month cannot be read", () => {
    expect(budgetText(HUNTER, 6)).toBe("7 of 25 Hunter searches used this month (18 left). This would use up to 6.");
    expect(budgetText(HUNTER, 0)).toContain("No search is needed");
    expect(budgetText({ monthly_limit: 25, used_this_month: null, remaining: null }, 3)).toContain("could not be read");
    expect(budgetText(null, 0)).toBe("No Hunter search is needed.");
  });

  it("flags a plan that is more than the month has left", () => {
    expect(overBudget(HUNTER, 18)).toBe(false);
    expect(overBudget(HUNTER, 19)).toBe(true);
    expect(overBudget(null, 99)).toBe(false);
  });

  it("never confirms a search the person did not approve, nothing chosen, or too many searches", () => {
    const list = [cand("a.com", "has_email", 0), cand("b.com", "needs_search", 3)];
    const p = plan(list, HUNTER);
    expect(canConfirm(p, new Set(), true)).toBe(false);
    expect(canConfirm(p, new Set(["b.com"]), false)).toBe(false);
    expect(canConfirm(p, new Set(["b.com"]), true)).toBe(true);
    expect(canConfirm(p, new Set(["a.com"]), false)).toBe(true);           // no search, so nothing to approve
    expect(canConfirm(plan(list, { monthly_limit: 25, used_this_month: 23, remaining: 2 }), new Set(["b.com"]), true)).toBe(false);
  });

  it("names the search on the button", () => {
    expect(confirmLabel(2, 6)).toBe("Add 2 companies and search Hunter (up to 6)");
    expect(confirmLabel(1, 0)).toBe("Add 1 company");
  });

  it("reads the server's own explanation", () => {
    expect(refillErrorMessage(new Error('409 Conflict: {"detail":"The proposal has changed"}'))).toBe("The proposal has changed");
    expect(refillErrorMessage(new Error("network down"))).toBe("network down");
  });

  it("says what happened afterwards", () => {
    expect(doneText(2, 6, true)).toContain("up to 6");
    expect(doneText(1, 0, false)).toBe("1 company added to the Top N. No Hunter search was needed.");
  });
});
