import { describe, expect, it } from "vitest";
import type { JobSourceReason, JobSourceStatus } from "./agents/research";
import { NOT_A_ZERO, jobDiscoveryView, reasonChip, reasonSource, unknownAtsChip } from "./jobDiscovery";

function reason(over: Partial<JobSourceReason> = {}): JobSourceReason {
  return {
    code: "blocked_403", label: "Careers page blocked (403)",
    detail: "The company's careers page refused our request (HTTP 403).",
    url: "https://bark.us/careers", http_status: 403, inaccessible: true, ...over,
  };
}

function status(over: Partial<JobSourceStatus> = {}): JobSourceStatus {
  return { access: null, vendor: null, candidate: null, ...over };
}

describe("reasonSource", () => {
  it("names the stored address and HTTP status", () => {
    expect(reasonSource(reason())).toBe(" Source: https://bark.us/careers (HTTP 403).");
  });
  it("gives the status alone, or nothing, when the record has less", () => {
    expect(reasonSource({ url: null, http_status: 429 })).toBe(" HTTP status: 429.");
    expect(reasonSource({ url: null, http_status: null })).toBe("");
  });
});

describe("reasonChip", () => {
  it("shows the API's label and says in the tooltip that an unread source is not a zero", () => {
    const chip = reasonChip(reason(), { jobs: true });
    expect(chip.label).toBe("Careers page blocked (403)");
    expect(chip.title).toContain("https://bark.us/careers (HTTP 403)");
    expect(chip.title).toContain(NOT_A_ZERO);
  });
  it("does not call a confirmed 'no open positions' unconfirmed", () => {
    const chip = reasonChip(reason({ code: "no_open_positions", label: "No open positions found", inaccessible: false,
      detail: "The company's careers page was read and lists no open roles.", http_status: 200 }), { jobs: true });
    expect(chip.title).not.toContain(NOT_A_ZERO);
  });
  it("adds nothing about zero to an ATS reason", () => {
    expect(reasonChip(reason()).title).not.toContain(NOT_A_ZERO);
  });
});

describe("unknownAtsChip with a reason from the API", () => {
  it("prefers the reason to the older access, vendor and candidate fallbacks", () => {
    const chip = unknownAtsChip({ ats_provider: null, job_source_status: status({
      reasons: { ats: reason({ code: "board_ownership_unconfirmed", label: "ATS board ownership unconfirmed (Lever)",
        inaccessible: false, provider: "lever", http_status: null }), jobs: null },
      candidate: { provider: "lever", token: "acme", state: "unconfirmed" },
    }) });
    expect(chip.label).toBe("ATS board ownership unconfirmed (Lever)");
  });
  it("never shows a reason for a company whose ATS is confirmed", () => {
    const chip = unknownAtsChip({ ats_provider: "greenhouse", job_source_status: status({
      reasons: { ats: reason(), jobs: null } }) });
    expect(chip.label).not.toBe("Careers page blocked (403)");
  });
  it("falls back to the older chip when an older API sends no reasons", () => {
    const chip = unknownAtsChip({ ats_provider: null, job_source_status: status() });
    expect(chip.label).toBeTruthy();
  });
});

describe("jobDiscoveryView with a reason", () => {
  const ledger = (outcome: string) => ({ _job_discovery: { outcome } });

  it("uses the reason as the headline of an unread source, with its address", () => {
    const view = jobDiscoveryView({ hiring_signal: "unknown", research_outcomes: ledger("incomplete_sources_inaccessible"),
      job_discovery_notes: "outcome=incomplete_sources_inaccessible", reason: reason({ code: "rate_limited_429",
        label: "Rate limited (429)", http_status: 429, detail: "The careers page throttled our request (HTTP 429)." }) });
    expect(view.kind).toBe("incomplete");
    expect(view.headline).toBe("Rate limited (429)");
    expect(view.detail).toContain("(HTTP 429)");
    expect(view.detail).toContain(NOT_A_ZERO);
  });

  it("replaces 'Job data unavailable' on an older record when the stored evidence gives a reason", () => {
    const view = jobDiscoveryView({ hiring_signal: "unknown", research_outcomes: {}, reason: reason({
      code: "no_careers_page", label: "No careers page found", inaccessible: false, url: "https://acme.com",
      http_status: null, detail: "The company's site was read and no careers page was found." }) });
    expect(view.kind).toBe("unknown_legacy");
    expect(view.headline).toBe("No careers page found");
    expect(view.headline).not.toBe("Job data unavailable");
  });

  it("still says 'Job data unavailable' when there is no reason at all", () => {
    const view = jobDiscoveryView({ hiring_signal: "unknown", research_outcomes: {} });
    expect(view.headline).toBe("Job data unavailable");
  });
});

describe("a re-check that read a board", () => {
  const roles = reason({
    code: "roles_found_on_recheck", label: "Open roles found on re-check, not yet applied", inaccessible: false,
    url: "https://riskonnect.com/company/careers/", http_status: null, provider: "adp",
    detail: "A re-check on 2026-12-15 verified 6 current roles on the company's ADP Workforce Now board. It has not been applied to the company, so none is counted yet.",
  });

  it("shows the API's label for the ATS it found, never as confirmed", () => {
    const chip = reasonChip(reason({
      code: "ats_found_on_recheck", label: "ATS found on re-check (ADP Workforce Now), not yet applied",
      inaccessible: false, url: "https://riskonnect.com/company/careers/", http_status: null, provider: "adp",
      detail: "A re-check on 2026-12-15 found and read the company's ADP Workforce Now board.",
    }));
    expect(chip.label).toBe("ATS found on re-check (ADP Workforce Now), not yet applied");
    expect(chip.label.toLowerCase()).not.toContain("confirmed");
  });

  it("does not call roles a re-check verified 'not a confirmed zero'", () => {
    const chip = reasonChip(roles, { jobs: true });
    expect(chip.title).toContain("none is counted yet");
    expect(chip.title).not.toContain(NOT_A_ZERO);
    const view = jobDiscoveryView({ hiring_signal: "unknown", research_outcomes: {}, reason: roles });
    expect(view.detail).not.toContain(NOT_A_ZERO);
    expect(view.headline).toBe("Open roles found on re-check, not yet applied");
  });
});
