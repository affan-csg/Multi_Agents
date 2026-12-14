import { describe, expect, it } from "vitest";
import {
  ATS_UNKNOWN_TITLE, NOT_A_ZERO, atsCandidate, OUTCOME_LABEL, UNCONFIRMED_JOBS_HINT, describeJobDiscoveryRun,
  describeUnconfirmedCauses, isOutcome, jobDiscoveryView, readableNotes, type JobDiscoveryInput,
} from "./jobDiscovery";

/** A company as the API returns it: the signal, the notes, and the discovery ledger in research_outcomes. */
function company(outcome: string, signal: JobDiscoveryInput["hiring_signal"], ledger: Record<string, unknown> = {},
  extra: Partial<JobDiscoveryInput> = {}): JobDiscoveryInput {
  return {
    hiring_signal: signal,
    job_discovery_notes: `outcome=${outcome}; ATS not detected`,
    research_outcomes: { _job_discovery: { outcome, ...ledger } },
    ...extra,
  };
}

const NEVER = /every (ATS|method)|exhausted|a verified ATS board was read|outcome=/i;

describe("readable job-discovery notes", () => {
  it("shows the outcome as its label, never the raw slug", () => {
    const text = readableNotes("outcome=incomplete_sources_inaccessible; ATS not detected; careers page reachable but no jobs found");
    expect(text).toBe(`${OUTCOME_LABEL.incomplete_sources_inaccessible}. ATS not detected; careers page reachable but no jobs found`);
    expect(text).not.toContain("outcome=");
    for (const slug of Object.keys(OUTCOME_LABEL)) expect(readableNotes(`outcome=${slug}`)).toBe(`${OUTCOME_LABEL[slug as keyof typeof OUTCOME_LABEL]}.`);
  });

  it("spells out a slug this version does not know and leaves older notes alone", () => {
    expect(readableNotes("outcome=a_new_state; x")).toBe("A new state. x");
    expect(readableNotes("ATS not detected; careers page reachable")).toBe("ATS not detected; careers page reachable");
    expect(readableNotes(null)).toBe("");
  });

  it("knows exactly the six outcomes", () => {
    expect(Object.keys(OUTCOME_LABEL).sort()).toEqual([
      "failed_technical_error", "incomplete_sources_inaccessible", "no_open_jobs_found",
      "verified_ats", "verified_careers_page", "verified_grounded_search",
    ]);
    expect(isOutcome("verified_ats")).toBe(true);
    expect(isOutcome("verified")).toBe(false);
  });
});

describe("the company status tells the outcomes apart", () => {
  it("verified through a job board, careers pages or a search, each said as it was found", () => {
    const board = jobDiscoveryView(company("verified_ats", "confirmed", { counted: 3 }, { verified: 3 }));
    expect(board).toMatchObject({ kind: "verified", tone: "ok", verified: 3, headline: "3 verified open roles" });
    expect(board.detail).toContain("read from the company's job board");
    const pages = jobDiscoveryView(company("verified_careers_page", "confirmed", { counted: 1 }, { verified: 1 }));
    expect(pages.headline).toBe("1 verified open role");
    expect(pages.detail).toContain("careers pages");
    expect(pages.detail).not.toMatch(/job board|ATS/i);               // the old copy claimed a verified ATS board
    const search = jobDiscoveryView(company("verified_grounded_search", "confirmed", { counted: 2 }, { verified: 2 }));
    expect(search.detail).toContain("grounded web search");
  });

  it("no open roles: 'none' says a source of the company's own was read; otherwise it is not a confirmed zero", () => {
    const none = jobDiscoveryView(company("no_open_jobs_found", "none", {}, { job_discovery_method: "ats" }));
    expect(none).toMatchObject({ kind: "none", headline: "No open roles" });
    expect(none.detail).toContain("job board was read");
    const careers = jobDiscoveryView(company("no_open_jobs_found", "none", {}, { job_discovery_method: "careers_page" }));
    expect(careers.detail).toContain("careers page was read");
    const unknown = jobDiscoveryView(company("no_open_jobs_found", "unknown"));
    expect(unknown).toMatchObject({ kind: "not_found", headline: "No open roles found" });
    expect(unknown.detail).toContain(NOT_A_ZERO);
  });

  it("incomplete discovery is not 'every method was exhausted' and says why", () => {
    const blocked = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", {
      inaccessible: 3, stages: { grounded: { status: "not_run" }, careers_page: { status: "unreachable" } } }));
    expect(blocked).toMatchObject({ kind: "incomplete", tone: "warn", headline: "Job discovery incomplete" });
    expect(blocked.detail).toContain(NOT_A_ZERO);
    expect(blocked.reasons).toEqual(expect.arrayContaining([
      "The grounded web search was not run (it is off unless it is enabled for the run).",
      "3 sources refused or could not be read (blocked, rate-limited or unavailable).",
      "None of the company's careers pages could be reached.",
    ]));
    const text = JSON.stringify(blocked);
    expect(text).not.toMatch(NEVER);
  });

  it.each([
    ["budget", { status: "quota", error: "this run's grounded job search budget (10 calls) is spent" }, "budget was already used up"],
    ["quota", { status: "quota", error: "GeminiQuotaBlocked: daily" }, "refused (quota or rate limit)"],
    ["failed", { status: "error", error: "timeout" }, "web search failed"],
  ])("a search that %s is explained as that", (_name, grounded, phrase) => {
    const view = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", { stages: { grounded } }));
    expect(view.reasons.join(" ")).toContain(phrase);
  });

  it("an incomplete discovery with no recorded cause still says it is incomplete", () => {
    const view = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown"));
    expect(view.reasons).toEqual(["No source confirmed an open role."]);
  });

  it("says a source was unreadable only when one was, never for an empty or missing page", () => {
    const nothingRefused = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", {
      inaccessible: 0, stages: { careers_page: { status: "no_careers_page" }, ats: { status: "empty" } } }));
    expect(nothingRefused.detail).toContain("No source the company controls confirmed an open role.");
    expect(nothingRefused.detail).not.toMatch(/refused|could not be read/);
    expect(nothingRefused.reasons.join(" ")).toContain("No careers page was found");

    const refused = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", {
      inaccessible: 1, stages: { ats: { status: "unreachable" } } }));
    expect(refused.detail).toContain("Some sources refused or could not be read.");
    expect(refused.reasons.join(" ")).toContain("job board refused or could not be read");
  });

  it("a board that refused is its own reason even when no source was counted as unreadable", () => {
    const view = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", {
      stages: { ats: { status: "unreachable" } } }));
    expect(view.detail).toContain("Some sources refused or could not be read.");
  });

  it("a board nothing showed was the company's, and a stage error, are named", () => {
    const view = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown", {
      stages: { ats: { status: "unproven" }, research_claims: { status: "failed" } } }));
    expect(view.reasons.join(" ")).toContain("nothing showed it belongs to this company");
    expect(view.reasons.join(" ")).toContain("Checking the roles research reported failed");
  });

  it("a technical failure is its own state", () => {
    const view = jobDiscoveryView(company("failed_technical_error", "unknown"));
    expect(view).toMatchObject({ kind: "failed", tone: "error", headline: "Job discovery failed" });
    expect(view.detail).toContain("technical error");
    expect(view.detail).toContain(NOT_A_ZERO);
  });

  it("research roles nothing confirmed are explained as unverified leads, not as jobs", () => {
    const view = jobDiscoveryView(company("incomplete_sources_inaccessible", "unknown",
      { research_claims: 4, unverified: 4, counted: 0 }));
    expect(view.unverified).toBe(4);
    expect(view.verified).toBe(0);
    expect(view.reasons.join(" ")).toContain("Research reported 4 roles that no page of the company's own confirmed");
    expect(view.detail).toContain("4 unverified leads were kept for reference");
    expect(view.detail).toContain("not counted or scored");
  });

  it("counts distinguish verified postings from unverified stored leads", () => {
    const view = jobDiscoveryView(company("verified_careers_page", "confirmed", { counted: 2, unverified: 3 }, { verified: 2 }));
    expect(view).toMatchObject({ verified: 2, unverified: 3, headline: "2 verified open roles" });
    expect(view.detail).toContain("3 unverified leads were kept for reference");
    // what the page lists wins over the ledger of the last discovery
    expect(jobDiscoveryView(company("verified_ats", "confirmed", { counted: 9 }, { verified: 4 })).verified).toBe(4);
    expect(jobDiscoveryView(company("verified_ats", "confirmed", { unverified: 1 }, { verified: 1 })).detail)
      .toContain("1 unverified lead was kept");
  });

  it("a confirmed company with nothing current says so instead of '0 verified open roles'", () => {
    const view = jobDiscoveryView(company("verified_ats", "confirmed", { counted: 3 }, { verified: 0 }));
    expect(view.kind).toBe("stale");
    expect(view.headline).toBe("No current verified open roles");
    expect(view.detail).toContain("14 days");
  });

  it("a run from before outcomes were recorded says only what its signal says", () => {
    const old = (signal: JobDiscoveryInput["hiring_signal"]) => jobDiscoveryView({
      hiring_signal: signal, job_discovery_notes: "ATS not detected; careers page reachable but no jobs found", verified: 0 });
    expect(old("unknown")).toMatchObject({ kind: "unknown_legacy", headline: "Job data unavailable" });
    expect(old("unknown").detail).toContain("did not record why");
    expect(old("none")).toMatchObject({ kind: "none_legacy" });
    expect(old("none").detail).not.toMatch(/ATS board/);              // "a verified ATS board was read" was untrue for a careers page
    for (const view of [old("unknown"), old("none")]) expect(JSON.stringify(view)).not.toMatch(NEVER);
  });

  it("reads the outcome from the notes when the ledger is missing", () => {
    const view = jobDiscoveryView({ hiring_signal: "unknown", job_discovery_notes: "outcome=failed_technical_error; boom" });
    expect(view.kind).toBe("failed");
  });

  it("never returns the old wording for any state", () => {
    for (const outcome of Object.keys(OUTCOME_LABEL)) {
      for (const signal of ["confirmed", "none", "unknown", null] as const) {
        const view = jobDiscoveryView(company(outcome, signal, { counted: 1 }, { verified: signal === "confirmed" ? 1 : 0 }));
        expect(JSON.stringify(view)).not.toMatch(NEVER);
      }
    }
  });

  it("the list and header hints never claim every method was exhausted", () => {
    for (const text of [ATS_UNKNOWN_TITLE, UNCONFIRMED_JOBS_HINT]) {
      expect(text).not.toMatch(/exhausted/i);
      expect(text).toMatch(/not a confirmed zero|does not show/i);
    }
  });
});

describe("run statistics", () => {
  it("summarises how job discovery concluded, apart for each outcome", () => {
    const text = describeJobDiscoveryRun({
      verified_ats: 7, verified_careers_page: 4, verified_grounded_search: 1, no_open_jobs_found: 3,
      incomplete_sources_inaccessible: 5, failed_technical_error: 1,
    }, 6);
    expect(text).toBe(
      "Job discovery: 12 with verified open roles (7 via job board, 4 via careers pages, 1 via web search); " +
      "3 with no open roles found; 5 incomplete (no open role confirmed; a source may have been unreadable or the web search not run); " +
      "1 failed with a technical error. 6 unverified leads kept for reference, not counted.");
  });

  it("is silent for a run that recorded no outcomes", () => {
    expect(describeJobDiscoveryRun(undefined)).toBeNull();
    expect(describeJobDiscoveryRun({})).toBeNull();
    expect(describeUnconfirmedCauses(undefined)).toBe("");
  });

  it("splits the companies without a confirmed signal by cause", () => {
    expect(describeUnconfirmedCauses({ incomplete_sources_inaccessible: 5, no_open_jobs_found: 2, failed_technical_error: 1, verified_ats: 9 }))
      .toBe(" (5 where no open role was confirmed and a source may have been unreadable or a web search not run, 2 where nothing was found, 1 with a technical error)");
  });
});

describe("a board seen but not confirmed", () => {
  const seen = (state: string, provider = "rippling") => ({
    ats_provider: null,
    research_outcomes: { _ats_detection: { version: 1, attempts: [], ats_candidate: { provider, token: "t", state } } },
  });

  it("is named for a person to read, marked unconfirmed, and never as the company's ATS", () => {
    const candidate = atsCandidate(seen("unproven_openings"));
    expect(candidate?.label).toBe("Rippling (unconfirmed)");
    expect(candidate?.title).toMatch(/none were counted/i);
    expect(candidate?.title).toContain(NOT_A_ZERO);
  });

  it("says why for a board that could not be read", () => {
    expect(atsCandidate(seen("unreachable", "workday"))?.title).toMatch(/could not be read/i);
  });

  it("says a linked board answered our request with an error, and still never calls it the company's ATS", () => {
    const candidate = atsCandidate(seen("rejected", "workday"));
    expect(candidate?.label).toBe("Workday (unconfirmed)");
    expect(candidate?.title).toMatch(/answered our request with an error/i);
    expect(candidate?.title).toContain(NOT_A_ZERO);
  });

  it("falls back to a general note for a state this version does not know", () => {
    expect(atsCandidate(seen("a_new_state"))?.title).toMatch(/not confirmed as this company's board/i);
  });

  it("names an unsupported job-board vendor the careers page links, as that and never as the company's ATS", () => {
    const hinted = (vendor: string) => ({
      ats_provider: null,
      research_outcomes: { _ats_detection: { version: 1, attempts: [], ats_vendor_hint: { vendor, host: "x.example", page: "p" } } },
    });
    const candidate = atsCandidate(hinted("iCIMS"));
    expect(candidate?.label).toBe("iCIMS (not supported)");
    expect(candidate?.title).toMatch(/cannot read that kind of board/i);
    expect(candidate?.title).toContain(NOT_A_ZERO);
    expect(atsCandidate({ ...hinted("iCIMS"), ats_provider: "greenhouse" })).toBeNull();
    // A board that was seen, even unconfirmed, is named before a vendor hint.
    const both = { ats_provider: null, research_outcomes: { _ats_detection: {
      ats_candidate: { provider: "workday", state: "unreachable" }, ats_vendor_hint: { vendor: "iCIMS" } } } };
    expect(atsCandidate(both)?.label).toBe("Workday (unconfirmed)");
  });

  it.each(["Comeet", "Paycor Recruiting"])("names %s as an unsupported vendor, not as the company's ATS", (vendor) => {
    const hinted = { ats_provider: null, research_outcomes: { _ats_detection: { ats_vendor_hint: { vendor, host: "x.example", page: "p" } } } };
    expect(atsCandidate(hinted)?.label).toBe(`${vendor} (not supported)`);
    expect(atsCandidate({ ...hinted, ats_provider: "lever" })).toBeNull();
  });

  it("is not shown when an ATS is recorded or nothing was seen", () => {
    expect(atsCandidate({ ...seen("cited_empty"), ats_provider: "greenhouse" })).toBeNull();
    expect(atsCandidate({ ats_provider: null, research_outcomes: { _ats_detection: { version: 1, attempts: [] } } })).toBeNull();
    expect(atsCandidate({ ats_provider: null, research_outcomes: null })).toBeNull();
    expect(atsCandidate({ ats_provider: null, research_outcomes: { _ats_detection: { ats_candidate: { state: "x" } } } })).toBeNull();
  });
});
