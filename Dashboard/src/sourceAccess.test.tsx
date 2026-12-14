import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { JobSourceStatus, SourceAccess } from "./agents/research";
import { JobDiscoveryStatus } from "./components/JobDiscoveryStatus";
import { NOT_A_ZERO, jobDiscoveryView, unknownAtsChip, type JobDiscoveryInput } from "./jobDiscovery";

const INCOMPLETE = { outcome: "incomplete_sources_inaccessible", inaccessible: 4 };

function access(over: Partial<SourceAccess> = {}): SourceAccess {
  const finding = {
    status: "blocked_403" as const, label: "Blocked (403)", kind: "careers_page" as const,
    url: "https://bark.us", urls: ["https://bark.us", "https://bark.us/careers"], http_status: 403,
    reason: "The company's site refused our requests with HTTP 403 (usually bot protection), so its careers pages could not be read.",
  };
  return {
    ...finding, sources: [finding], requests_skipped: 5, manual_review: true,
    next_step: "Not retried while the site refuses: open the page in a browser to see whether it lists jobs.", ...over,
  };
}

function input(ledger: Record<string, unknown>, extra: Partial<JobDiscoveryInput> = {}): JobDiscoveryInput {
  return {
    hiring_signal: "unknown", job_discovery_notes: `outcome=${ledger.outcome}; ATS not detected`,
    research_outcomes: { _job_discovery: ledger }, ...extra,
  };
}

describe("a source that could not be read", () => {
  it("replaces the generic 'incomplete' with the explicit status, its reason and the affected address", () => {
    const view = jobDiscoveryView(input(INCOMPLETE, { source_access: access() }));
    expect(view.kind).toBe("blocked");
    expect(view.headline).toBe("Careers site not read: Blocked (403)");
    expect(view.detail).toContain("HTTP 403");
    expect(view.detail).toContain(NOT_A_ZERO);
    expect(view.reasons.join(" ")).toContain("open the page in a browser");
    expect(view.reasons.join(" ")).toContain("5 addresses on that site were not requested again");
    expect(view.access?.url).toBe("https://bark.us");
  });

  it("says a job board when the board is what was refused, and keeps the other sources that had trouble", () => {
    const board = access({
      status: "rate_limited_429", label: "Rate limited (429)", kind: "job_board", http_status: 429,
      url: "https://x.wd5.myworkdayjobs.com/en-US/Site", reason: "The Workday board the company's pages point to throttled our request (HTTP 429).",
      requests_skipped: 0, next_step: "Temporary: a later re-check may read it.",
    });
    const view = jobDiscoveryView(input(INCOMPLETE, { source_access: { ...board, sources: [board, access().sources[0]] } }));
    expect(view.headline).toBe("Job board not read: Rate limited (429)");
    expect(view.reasons.join(" ")).toContain("Temporary: a later re-check may read it.");
    expect(view.reasons.join(" ")).toContain("Blocked (403): The company's site refused");
  });

  it("is never said of a company with no careers page, or of one whose page was read and lists no roles", () => {
    const none = jobDiscoveryView({ hiring_signal: "none", job_discovery_method: "careers_page",
      research_outcomes: { _job_discovery: { outcome: "no_open_jobs_found" } }, job_discovery_notes: "outcome=no_open_jobs_found" });
    expect(none.kind).toBe("none");
    const noPage = jobDiscoveryView(input({ ...INCOMPLETE, stages: { careers_page: { status: "no_careers_page" } } }));
    expect(noPage.kind).toBe("incomplete");
    expect(noPage.reasons.join(" ")).toContain("No careers page was found");
    expect(noPage.access).toBeUndefined();
  });

  it("never hides a verified role behind a blocked source", () => {
    const view = jobDiscoveryView(input({ outcome: "verified_ats", counted: 2 }, { source_access: access(), verified: 2, hiring_signal: "confirmed" }));
    expect(view.kind).toBe("verified");
  });
});

describe("the chip that replaces 'ATS unknown'", () => {
  const status = (over: Partial<JobSourceStatus>): JobSourceStatus => ({ access: null, vendor: null, candidate: null, ...over });

  it("names the refusal first, with its reason and address in the tooltip", () => {
    const chip = unknownAtsChip({ ats_provider: null, job_source_status: status({ access: access(), candidate: { provider: "rippling", state: "cited_unproven" } }) });
    expect(chip.label).toBe("Blocked (403)");
    expect(chip.title).toContain("HTTP 403");
    expect(chip.title).toContain("https://bark.us");
    expect(chip.title).toContain(NOT_A_ZERO);
  });

  it.each([
    ["javascript_required", "JavaScript required"], ["access_denied", "Access denied"],
    ["source_unavailable", "Source unavailable"], ["rate_limited_429", "Rate limited (429)"],
  ] as const)("shows %s as %s", (code, label) => {
    expect(unknownAtsChip({ ats_provider: null, job_source_status: status({ access: access({ status: code, label }) }) }).label).toBe(label);
  });

  it("says an unsupported vendor or an unconfirmed board when nothing refused, and 'ATS unknown' only when nothing was seen", () => {
    expect(unknownAtsChip({ ats_provider: null, job_source_status: status({ vendor: { vendor: "TriNet Hire", host: "app.trinethire.com" } }) }).label)
      .toBe("TriNet Hire (not supported)");
    expect(unknownAtsChip({ ats_provider: null, job_source_status: status({ candidate: { provider: "rippling", state: "cited_unproven" } }) }).label)
      .toBe("Rippling (unconfirmed)");
    expect(unknownAtsChip({ ats_provider: null, job_source_status: status({}) }).label).toBe("ATS unknown");
    expect(unknownAtsChip({ ats_provider: null, research_outcomes: null }).label).toBe("ATS unknown");     // an older Research
  });

  it("does not call a board Research reads now 'not supported', and never calls several boards the company's", () => {
    const readable = unknownAtsChip({
      ats_provider: null,
      job_source_status: status({ vendor: { vendor: "ADP", host: "workforcenow.adp.com", readable: true } }),
    });
    expect(readable.label).toBe("ADP (not yet re-checked)");
    expect(readable.label).not.toContain("not supported");
    expect(readable.title).toContain("csg redetect-ats");
    expect(readable.title).toContain(NOT_A_ZERO);
    const several = unknownAtsChip({
      ats_provider: null,
      job_source_status: status({ candidate: { provider: "adp", state: "ambiguous", boards: ["a", "b"] } }),
    });
    expect(several.label).toBe("ADP Workforce Now (unconfirmed)");
    expect(several.title).toContain("more than one board");
  });

  it("carries the service behind a refusal and when to look again in the status it is given", () => {
    const chip = unknownAtsChip({
      ats_provider: null,
      job_source_status: status({ access: access({ protection: "Cloudflare", retry_after: "2026-12-17T10:00:00Z" }) }),
    });
    expect(chip.label).toBe("Blocked (403)");
  });
});

describe("JobDiscoveryStatus for a source that could not be read", () => {
  it("shows the status, the HTTP code and the affected address as a safe link", () => {
    const out = renderToStaticMarkup(<JobDiscoveryStatus input={input(INCOMPLETE, { source_access: access() })} />);
    expect(out).toContain('data-kind="blocked"');
    expect(out).toContain("Careers site not read: Blocked (403).");
    expect(out).toContain("(HTTP 403)");
    expect(out).toContain('<a href="https://bark.us" target="_blank" rel="noreferrer noopener">https://bark.us</a>');
    expect(out).toContain("and 1 more address");
    expect(out).toContain("open the page in a browser");
    expect(out).not.toMatch(/outcome=|no careers page|no open roles/i);
  });

  it("shows a board that has no web address as text, never as a link", () => {
    const board = access({ kind: "job_board", url: "Workday board 'acme/wd5/Site'", urls: ["Workday board 'acme/wd5/Site'"] });
    const out = renderToStaticMarkup(<JobDiscoveryStatus input={input(INCOMPLETE, { source_access: board })} />);
    expect(out).toContain("Workday board &#x27;acme/wd5/Site&#x27;");
    expect(out).not.toContain("<a ");
  });
});
