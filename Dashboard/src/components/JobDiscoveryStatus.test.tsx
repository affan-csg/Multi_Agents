import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { JobDiscoveryStatus } from "./JobDiscoveryStatus";

const NEVER = /every (ATS|method)|exhausted|a verified ATS board was read|outcome=/i;

function html(outcome: string, signal: "confirmed" | "none" | "unknown", ledger: object = {}, verified = 0, notes?: string) {
  return renderToStaticMarkup(<JobDiscoveryStatus input={{
    hiring_signal: signal, job_discovery_notes: notes ?? `outcome=${outcome}; ATS not detected`, verified,
    research_outcomes: { _job_discovery: { outcome, ...ledger } } }} />);
}

describe("JobDiscoveryStatus", () => {
  it("shows an incomplete discovery with its reasons and a readable note", () => {
    const out = html("incomplete_sources_inaccessible", "unknown", { inaccessible: 2, stages: { grounded: { status: "not_run" } } });
    expect(out).toContain("Job discovery incomplete.");
    expect(out).toContain("not a confirmed zero");
    expect(out).toContain("The grounded web search was not run");
    expect(out).toContain("Incomplete: no open role was confirmed (a source may have been unreadable, or the web search was not run). ATS not detected");
    expect(out).toContain("Some sources refused or could not be read.");
    expect(out).toContain('data-kind="incomplete"');
    expect(out).not.toMatch(NEVER);
  });

  it("shows a verified result with its source and the unverified leads kept apart", () => {
    const out = html("verified_careers_page", "confirmed", { counted: 2, unverified: 3 }, 2);
    expect(out).toContain("2 verified open roles.");
    expect(out).toContain("confirmed on the company&#x27;s own careers pages");
    expect(out).toContain("3 unverified leads were kept for reference");
    expect(out).toContain('data-kind="verified"');
    expect(out).not.toMatch(/ATS board/);
  });

  it("tells no open roles, a technical failure and an older record apart", () => {
    expect(html("no_open_jobs_found", "none")).toContain('data-kind="none"');
    expect(html("failed_technical_error", "unknown")).toContain('data-kind="failed"');
    expect(html("failed_technical_error", "unknown")).toContain("job-status--error");
    const old = renderToStaticMarkup(<JobDiscoveryStatus input={{ hiring_signal: "unknown", job_discovery_notes: null }} />);
    expect(old).toContain('data-kind="unknown_legacy"');
    expect(old).not.toContain("Discovery details");
    expect(old).not.toMatch(NEVER);
  });
});
