import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import type {
  FeedbackItemDetail, FeedbackOverview, FeedbackPatterns, OutcomeBlock, PromptUsage,
} from "./agents/learning";
import {
  comparisonStatement, examplesStatement, outcomeLine, patternStatusLabel, pipelineSteps, promptInclusion,
} from "./feedbackLearning";

// The page module reaches the API client, which reads `window` at import time: stub it, then import (same as the
// other page-level tests).
let C: typeof import("./pages/outreach/LearningFeedback");
beforeAll(async () => {
  vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
  vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => {}, removeItem: () => {} });
  C = await import("./pages/outreach/LearningFeedback");
});

const block = (over: Partial<OutcomeBlock> = {}): OutcomeBlock => ({
  n: 0, replied: 0, positive: 0, booked: 0, declined: 0, reply_rate: null, positive_rate: null, ...over,
});

const overview = (over: Partial<FeedbackOverview> = {}): FeedbackOverview => ({
  migration: { file: "017_draft_snapshots.sql", applied: true, message: null },
  capture: {
    snapshots: 74, by_kind: { human_edit: 28 }, items_with_snapshots: 30, items_with_original_ai: 0, items_with_typed_edit: 28,
    items_with_directed_revision: 0, items_approved: 29, items_sent_recorded: 15, backfilled_snapshots: 74,
    comparable_edit_pairs: 0, capture_failures: 0,
  },
  examples: { enabled: true, max_per_prompt: 2, eligible: 26, with_positive_reply: 0, style_only: 26, excluded: { "the recipient declined; not used as a model": 2 }, from_backfill: 26 },
  outcomes: {
    sent: 15, mature: 0, waiting_to_mature: 15, maturity_days: 7, replied_so_far: 2, positive_so_far: 0, booked_so_far: 0,
    declined_so_far: 2, mature_overall: block(),
    mature_by_lineage: { edited: block(), unedited_ai: block(), unknown: block() },
  },
  thresholds: { min_edits_for_pattern: 20, min_group_size: 10, min_effect_pct_points: 1.5, recurring_pattern_pct: 30, maturity_days: 7 },
  ...over,
});

const usage = (over: Partial<PromptUsage> = {}): PromptUsage => ({
  usage_logging: { applied: true, message: null }, total_prompts_with_guidance: 3, by_purpose: { redraft: 3 }, example_uses: {},
  wording: "'Included in prompts' means the guidance was in the prompt sent to Gemini; it does not prove it changed the email.",
  insights: [
    { pattern_key: "edit_pattern:shorter_body", label: "Editing habit: shortens the body", category: "human_edit_pattern", status: "active",
      confidence: "low", evidence_count: 22, in_prompts_now: true, why_not: null, included_in_prompts: 3,
      prompt_line: "- Reviewers shorten the body in 100.0% of the AI drafts they changed (22 of 22 edits)", last_included_at: null },
    { pattern_key: "shorter_cta", label: "Shorter CTAs", category: "cta", status: "insufficient_data", confidence: "low", evidence_count: 4,
      in_prompts_now: false, why_not: "not enough evidence yet (below the sample-size or effect-size gate)", prompt_line: null,
      included_in_prompts: 0, last_included_at: null },
  ],
  ...over,
});

const patterns = (over: Partial<FeedbackPatterns> = {}): FeedbackPatterns => ({
  migration: { file: "017_draft_snapshots.sql", applied: true, message: null }, edit_pairs: 0, enough_edits_to_generalise: false,
  patterns: [], style_human_written: { n: 0 }, style_unedited_ai: { n: 0 },
  edited_vs_unedited: {
    edited: block(), unedited_ai: block(), unknown_lineage: block(), comparable: false,
    statement: "Not enough to compare yet: each group needs at least 10 sent emails that are 7+ days old (edited: 0, unedited AI: 0). No conclusion is drawn.",
  },
  ...over,
});

describe("the pipeline steps tell the truth about what is working", () => {
  it("is blocked, and says which migration to apply, when the lifecycle table is missing", () => {
    const steps = pipelineSteps(overview({ migration: { file: "017_draft_snapshots.sql", applied: false, message: "apply it" } }), undefined);
    expect(steps[0].state).toBe("blocked");
    expect(steps[0].text).toContain("apply migration 017_draft_snapshots.sql");
    expect(steps[1].state).toBe("blocked");
  });
  it("waits for data instead of claiming it learns, until enough edits are compared", () => {
    const steps = pipelineSteps(overview(), usage());
    expect(steps.map((s) => s.state)).toEqual(["working", "waiting", "working", "waiting"]);
    expect(steps[1].text).toContain("0 edits with a recorded AI draft so far; at least 20 are needed");
    expect(steps[3].text).toContain("Too few to say whether editing helps");
  });
  it("reports capture failures instead of hiding them", () => {
    const o = overview();
    o.capture.capture_failures = 2;
    const step = pipelineSteps(o, undefined)[0];
    expect(step.state).toBe("waiting");
    expect(step.text).toContain("2 capture failures logged");
  });
  it("counts what actually reached a prompt", () => {
    expect(pipelineSteps(overview(), usage())[2].text).toContain("1 insight and up to 2 examples");
    expect(pipelineSteps(overview(), usage())[2].text).toContain("included in 3 prompts");
  });
});

describe("wording about outcomes and comparisons", () => {
  it("never calls a sent email a success", () => {
    expect(outcomeLine(block({ n: 5, replied: 0, positive: 0, reply_rate: 0, positive_rate: 0 }))).toBe("5 sent · 0 replied (0%) · 0 positive (0%) · 0 declined");
    expect(outcomeLine(block())).toBe("no emails yet");
  });
  it("draws no conclusion when the groups are too small", () => {
    expect(comparisonStatement(patterns())).toContain("No conclusion is drawn.");
  });
  it("calls a real gap an observed difference, not a cause", () => {
    const p = patterns();
    p.edited_vs_unedited = { ...p.edited_vs_unedited, comparable: true, statement: "Both groups have enough mature sent emails to compare.",
      edited: block({ n: 15, replied: 9, reply_rate: 60 }), unedited_ai: block({ n: 15, replied: 3, reply_rate: 20 }) };
    const text = comparisonStatement(p);
    expect(text).toContain("Human-edited emails have the higher reply rate (60% vs 20%)");
    expect(text).toContain("not proof that editing causes it");
  });
  it("labels a habit by whether there are enough edits", () => {
    expect(patternStatusLabel("insufficient_data", 8, 20)).toBe("Too few edits yet (8 of 20)");
    expect(patternStatusLabel("active", 22, 20)).toBe("Recurring habit");
  });
});

describe("examples and prompts", () => {
  it("says examples are style only unless a positive reply is on record", () => {
    const text = examplesStatement(undefined, overview());
    expect(text).toContain("26 human-written emails can be shown to Gemini as style examples (at most 2 per prompt");
    expect(text).toContain("0 have a recorded positive reply; 26 are style examples only");
    expect(text).toContain("being sent or approved is not treated as success");
  });
  it("says there are none when there are none", () => {
    const o = overview();
    o.examples.eligible = 0;
    expect(examplesStatement(undefined, o)).toBe("No human-written examples are available yet, so Gemini is given none.");
  });
  it("says whether an insight is in the prompt now and how often it was included", () => {
    expect(promptInclusion(usage().insights[0])).toBe("In Gemini's prompt now · included in 3 prompts");
    expect(promptInclusion(usage().insights[1])).toContain("Not in prompts: not enough evidence yet");
    expect(promptInclusion({ in_prompts_now: true, included_in_prompts: 0, why_not: null })).toContain("not yet included in a draft");
  });
});

describe("the rendered tab", () => {
  it("shows the migration banner and the honest stage statuses", () => {
    const html = renderToStaticMarkup(<C.FeedbackHeadline overview={overview({ migration: { file: "017_draft_snapshots.sql", applied: false, message: "Apply 017 first." } })} />);
    expect(html).toContain("Apply 017 first.");
    expect(html).toContain("Not running");
  });
  it("shows sent vs too-recent counts and the not-a-success note", () => {
    const html = renderToStaticMarkup(<C.OutcomesCard overview={overview()} patterns={patterns()} />);
    expect(html).toContain("Only emails that were actually sent have an outcome");
    expect(html).toContain("Too recent for a rate");
    expect(html).toContain("Being sent is not treated as success");
    expect(html).toContain("No conclusion is drawn");
  });
  it("lists a habit only when it has been seen, with its share", () => {
    const html = renderToStaticMarkup(<C.PatternsCard overview={overview()} patterns={patterns({ edit_pairs: 22, enough_edits_to_generalise: true,
      patterns: [{ pattern_key: "shorter_body", label: "Shortens the body", count: 22, n: 22, pct: 100, status: "active", confidence: "low" },
                 { pattern_key: "longer_body", label: "Lengthens the body", count: 0, n: 22, pct: 0, status: "not_recurring", confidence: null }] })} />);
    expect(html).toContain("Shortens the body");
    expect(html).toContain("22 of 22");
    expect(html).toContain("Recurring habit");
    expect(html).not.toContain("Lengthens the body");
    expect(html).toContain("not proof it improves replies");
  });
  it("lists the insights with whether each is in Gemini's prompt", () => {
    const html = renderToStaticMarkup(<C.PromptUsageCard usage={usage()} />);
    expect(html).toContain("Reviewers shorten the body in 100.0%");
    expect(html).toContain("In Gemini&#x27;s prompt now · included in 3 prompts");
    expect(html).toContain("Not enough evidence yet");
    expect(html).toContain("does not prove it changed the email");
  });
  it("shows the example count and what was not used", () => {
    const html = renderToStaticMarkup(<C.ExamplesCard overview={overview()} examples={{ eligible: [{ item_id: "i1", research_domain: "a.com", company: "Alpha",
      outcome: "approved_not_sent", outcome_label: "approved for sending; not sent yet (style only)", tier: "B", industry: null, words: 70, backfilled: true,
      campaign_id: "c1", subject: "s" }], excluded: [], note: "" }} />);
    expect(html).toContain("Alpha");
    expect(html).toContain("style only");
    expect(html).toContain("Existing email (kept from the database)");
    expect(html).toContain("the recipient declined; not used as a model");
  });
  it("shows the AI draft beside the human version, and says plainly when the original was never recorded", () => {
    const base = { company: "Alpha", item_id: "i1", research_domain: "a.com", stage: "pending", sent_at: null, lineage: "edited" as const };
    const snap = (kind: "ai_draft" | "human_edit", body: string, backfilled = false) => ({ snapshot_id: kind, kind, source: "manual", actor: "user",
      created_at: "2026-12-20T10:00:00Z", backfilled, original_ai_available: null, subject: "Subj", body, instruction: null, detail: {}, to_email: null, contact_name: null });
    const full: FeedbackItemDetail = { ...base, snapshots: [snap("ai_draft", "AI TEXT"), snap("human_edit", "HUMAN TEXT")],
      compared: { before: "ai_draft", after: "human_edit" }, detected_patterns: [{ pattern_key: "shorter_body", label: "Shortens the body" }], notes: [] };
    const html = renderToStaticMarkup(<C.LifecycleDrawer detail={full} onClose={() => undefined} />);
    expect(html.indexOf("AI TEXT")).toBeLessThan(html.indexOf("HUMAN TEXT"));
    expect(html).toContain("AI draft");
    expect(html).toContain("Human-edited draft");
    expect(html).toContain("Shortens the body");

    const legacy: FeedbackItemDetail = { ...base, snapshots: [snap("human_edit", "HUMAN TEXT", true)], compared: null, detected_patterns: [],
      notes: ["The original AI draft was not recorded for this email."] };
    const text = renderToStaticMarkup(<C.LifecycleDrawer detail={legacy} onClose={() => undefined} />);
    expect(text).toContain("The original AI draft was not recorded for this email.");
    expect(text).toContain("No comparison is possible");
    expect(text).toContain("kept from existing data (original AI draft not recorded)");
  });
});
