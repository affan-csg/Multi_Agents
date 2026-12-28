/**
 * How job discovery concluded for a company or a run, in words a person can act on.
 *
 * Research_Agent's `jobs_discovery.py` records one of six outcomes (never collapsed into each
 * other) in `research_outcomes._job_discovery`, at the head of `job_discovery_notes`
 * (`outcome=slug; ...`) and in the run's `job_discovery_outcomes`. `hiring_signal` stays
 * confirmed | none | unknown, and only "none" means a source of the company's own was read
 * and lists nothing. Everything else that has no verified role is NOT a confirmed zero.
 *
 * The labels match Research_Agent/src/csg/job_outcomes.py (a Python test fails on drift).
 */

import type { JobSourceReason, JobSourceStatus, SourceAccess } from "./agents/research";

export type JobDiscoveryOutcome =
  | "verified_ats"
  | "verified_careers_page"
  | "verified_grounded_search"
  | "no_open_jobs_found"
  | "incomplete_sources_inaccessible"
  | "failed_technical_error";

export const OUTCOME_LABEL: Record<JobDiscoveryOutcome, string> = {
  verified_ats: "Verified: open roles read from the company's job board",
  verified_careers_page: "Verified: open roles confirmed on the company's own careers pages",
  verified_grounded_search:
    "Verified: open roles found by a grounded web search and confirmed on the employer's own source",
  no_open_jobs_found: "No open roles found",
  incomplete_sources_inaccessible: "Incomplete: no open role was confirmed (a source may have been unreadable, or the web search was not run)",
  failed_technical_error: "Technical failure: job discovery hit an error before it could finish",
};

export function isOutcome(value: unknown): value is JobDiscoveryOutcome {
  return typeof value === "string" && value in OUTCOME_LABEL;
}

/** Said wherever a company has no verified role and its own sources did not say it has none. */
export const NOT_A_ZERO = "This is not a confirmed zero: whether the company is hiring is unknown.";

/** Jobs reasons that already say whether roles were seen (a confirmed zero, or roles a re-check verified but that are
 *  not applied yet), so "not a confirmed zero" would contradict them. */
const SAYS_WHETHER_HIRING: ReadonlySet<string> = new Set(["no_open_positions", "roles_found_on_recheck"]);

/** Tooltip for a list row, which carries the hiring signal but not the full ledger. */
export const UNCONFIRMED_JOBS_HINT =
  "No open role was confirmed for this company. That is not a confirmed zero: sources may have been " +
  "blocked or unreadable, the web search may not have run, or nothing was found.";

export type JobDiscoveryKind =
  | "verified"          // at least one verified open role
  | "none"              // a source of the company's own was read and lists none
  | "not_found"         // every source answered, nothing found, but none of the company's own says "none"
  | "incomplete"        // a source could not be read, or the search was not run
  | "failed"            // an error stopped a stage
  | "stale"             // roles were confirmed when discovery ran, none is current now
  | "unknown_legacy"    // an older run that did not record why
  | "none_legacy"
  | "blocked";          // the company's site or job board refused, throttled or could not be shown (Research's source_access)

export interface JobDiscoveryView {
  /** Set when `kind` is "blocked": the finding to show with its address and reason. */
  access?: SourceAccess;
  kind: JobDiscoveryKind;
  outcome: JobDiscoveryOutcome | null;
  tone: "ok" | "neutral" | "warn" | "error";
  headline: string;
  detail: string;
  /** Why discovery is incomplete or found nothing, one plain sentence each. */
  reasons: string[];
  /** Openings confirmed current (the ones scoring counts). */
  verified: number;
  /** Stored leads no employer source confirmed (kept for reference, never counted or scored). */
  unverified: number;
}

interface Stage {
  status?: string;
  error?: string;
  reason?: string;
}

interface Ledger {
  outcome?: unknown;
  counted?: unknown;
  unverified?: unknown;
  inaccessible?: unknown;
  research_claims?: unknown;
  moved_to?: string;
  stages?: Record<string, Stage>;
}

export interface JobDiscoveryInput {
  hiring_signal?: "confirmed" | "none" | "unknown" | null;
  job_discovery_method?: string | null;
  job_discovery_notes?: string | null;
  research_outcomes?: Record<string, unknown> | null;
  /** Postings the page lists (the API returns only verified ones). */
  verified?: number;
  /** Why the company's sources could not be read, from the API's `job_source_status.access`. */
  source_access?: SourceAccess | null;
  /** Why no open role is confirmed, from the API's `job_source_status.reasons.jobs` (absent from an older API). */
  reason?: JobSourceReason | null;
}

const LEADING_SLUG = /^\s*outcome=([a-z_]+)\s*(?:;\s*)?/;

/** Notes with the leading `outcome=slug` shown as its label. Older notes are returned as they are. */
export function readableNotes(notes: string | null | undefined): string {
  if (!notes) return "";
  const match = LEADING_SLUG.exec(notes);
  if (!match) return notes;
  const slug = match[1];
  const label = isOutcome(slug) ? OUTCOME_LABEL[slug] : slug.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());
  const rest = notes.slice(match[0].length).trim();
  return rest ? `${label}. ${rest}` : `${label}.`;
}

function ledgerOf(input: JobDiscoveryInput): Ledger | null {
  const raw = input.research_outcomes?._job_discovery;
  return raw && typeof raw === "object" ? (raw as Ledger) : null;
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function outcomeOf(input: JobDiscoveryInput, ledger: Ledger | null): JobDiscoveryOutcome | null {
  if (isOutcome(ledger?.outcome)) return ledger.outcome;
  const slug = LEADING_SLUG.exec(input.job_discovery_notes ?? "")?.[1];
  return isOutcome(slug) ? slug : null;
}

/** Why no role was confirmed, from what each stage recorded. */
function reasonsFor(ledger: Ledger | null): string[] {
  if (!ledger) return [];
  const stages = ledger.stages ?? {};
  const reasons: string[] = [];
  const search = stages.grounded;
  if (search) {
    if (search.status === "not_run") {
      reasons.push("The grounded web search was not run (it is off unless it is enabled for the run).");
    } else if (search.status === "quota") {
      reasons.push(
        /budget/i.test(search.error ?? "")
          ? "The run's grounded web-search budget was already used up, so this company was not searched."
          : "The grounded web search was refused (quota or rate limit) and can be retried later.",
      );
    } else if (search.status === "error") {
      reasons.push("The grounded web search failed.");
    }
  }
  const unreadable = count(ledger.inaccessible);
  if (unreadable) {
    reasons.push(`${plural(unreadable, "source")} refused or could not be read (blocked, rate-limited or unavailable).`);
  }
  if (ledger.moved_to) {
    reasons.push(`The company's site or careers pages now lead to ${ledger.moved_to}, another domain. ` +
      "Check there by hand: nothing on it was counted as this company's.");
  }
  if (stages.careers_page?.status === "unreachable") {
    reasons.push("None of the company's careers pages could be reached.");
  }
  if (stages.careers_page?.status === "no_careers_page") {
    reasons.push("No careers page was found: only the company's home page (or a page that repeats it) answered.");
  }
  if (stages.ats?.status === "unreachable") {
    reasons.push("The company's job board refused or could not be read, so it is not known whether it has openings.");
  }
  if (stages.ats?.status === "unproven") {
    reasons.push("A job board was found, but nothing showed it belongs to this company, so its openings were not counted.");
  }
  if (stages.ats?.status === "failed") reasons.push("The company's job board could not be read (an error occurred).");
  if (stages.careers_page?.status === "failed") reasons.push("Reading the careers pages failed (an error occurred).");
  if (stages.research_claims?.status === "failed") reasons.push("Checking the roles research reported failed (an error occurred).");
  const claims = count(ledger.research_claims);
  if (claims && !count(ledger.counted)) {
    reasons.push(
      `Research reported ${plural(claims, "role")} that no page of the company's own confirmed; ` +
        "they are kept as unverified leads and not counted.",
    );
  }
  return reasons;
}

/** What a person can do about a source that could not be read, and which other sources had the same trouble. */
function blockedReasons(access: SourceAccess): string[] {
  const reasons = [access.next_step];
  const others = access.sources.filter((source) => source.url !== access.url || source.status !== access.status);
  for (const source of others) reasons.push(`${source.label}: ${source.reason}`);
  if (access.requests_skipped > 0) {
    reasons.push(
      `${plural(access.requests_skipped, "address", "addresses")} on that site ${access.requests_skipped === 1 ? "was" : "were"} not requested ` +
        "again once it refused; they are kept in the record for review.",
    );
  }
  return reasons;
}

/** The address as a link only when it is a web address; a board name is shown as text. */
export function isWebAddress(value: string | null | undefined): value is string {
  return typeof value === "string" && /^https?:\/\//i.test(value);
}

/** Where a reason rests: the stored address and HTTP status, when the record has them. */
export function reasonSource(reason: Pick<JobSourceReason, "url" | "http_status">): string {
  if (reason.url) return ` Source: ${reason.url}${reason.http_status ? ` (HTTP ${reason.http_status})` : ""}.`;
  return reason.http_status ? ` HTTP status: ${reason.http_status}.` : "";
}

/** Label and tooltip for a reason from the API (`job_source_reason` / `job_source_status.reasons`). A jobs
 *  reason other than a confirmed "no open positions" is never a confirmed zero, and its tooltip says so. */
export function reasonChip(reason: JobSourceReason, opts: { jobs?: boolean } = {}): { label: string; title: string } {
  const zero = opts.jobs && !SAYS_WHETHER_HIRING.has(reason.code) ? ` ${NOT_A_ZERO}` : "";
  return { label: reason.label, title: `${reason.detail}${reasonSource(reason)}${zero}`.trim() };
}

/** Tooltip and label for the chip that replaces "ATS unknown" when the cause is known. */
export function sourceAccessChip(access: SourceAccess): { label: string; title: string } {
  return {
    label: access.label,
    title: `${access.reason} Affected address: ${access.url}. ${NOT_A_ZERO}`,
  };
}

const VIA: Partial<Record<JobDiscoveryOutcome, string>> = {
  verified_ats: "read from the company's job board",
  verified_careers_page: "confirmed on the company's own careers pages",
  verified_grounded_search: "found by a grounded web search and confirmed on the employer's own source",
};

/** Whether any source refused, failed or could not be reached, from what the stages recorded. */
function sourcesUnreadable(ledger: Ledger | null): boolean {
  if (!ledger) return false;
  const stages = ledger.stages ?? {};
  return count(ledger.inaccessible) > 0
    || stages.careers_page?.status === "unreachable"
    || stages.ats?.status === "unreachable";
}

export function jobDiscoveryView(input: JobDiscoveryInput): JobDiscoveryView {
  const ledger = ledgerOf(input);
  const outcome = outcomeOf(input, ledger);
  const signal = input.hiring_signal ?? "unknown";
  // What the page lists is what counts; the ledger speaks for the last discovery run.
  const verified = input.verified !== undefined ? count(input.verified) : count(ledger?.counted);
  const unverified = count(ledger?.unverified);
  const reasons = reasonsFor(ledger);
  const leads = unverified
    ? ` ${plural(unverified, "unverified lead")} ${unverified === 1 ? "was" : "were"} kept for reference; ` +
      "unverified leads are not counted or scored."
    : "";
  const base = { outcome, verified, unverified, reasons };

  if (verified === 0 && signal === "confirmed") {
    return {
      ...base, kind: "stale", tone: "warn",
      headline: "No current verified open roles",
      detail: "Open roles were confirmed when job discovery ran, but none has been read from the employer's own " +
        `source recently enough to count now (a confirmation expires after 14 days).${leads}`,
    };
  }
  if (verified > 0) {
    const via = outcome ? VIA[outcome] : undefined;
    return {
      ...base, kind: "verified", tone: "ok",
      headline: `${plural(verified, "verified open role")}`,
      detail: `${via ? `Verified roles ${via}.` : "Verified against the employer's own source."}${leads}`,
    };
  }
  if (outcome === "failed_technical_error") {
    return {
      ...base, kind: "failed", tone: "error",
      headline: "Job discovery failed",
      detail: `A technical error stopped job discovery before it could finish. ${NOT_A_ZERO}${leads}`,
    };
  }
  const reason = input.reason ?? null;
  if (outcome === "incomplete_sources_inaccessible" && input.source_access) {
    const access = input.source_access;
    return {
      ...base, access, kind: "blocked", tone: "warn",
      headline: reason?.inaccessible
        ? reason.label
        : `${access.kind === "job_board" ? "Job board" : "Careers site"} not read: ${access.label}`,
      detail: `${access.reason} ${NOT_A_ZERO}${leads}`,
      reasons: blockedReasons(access),
    };
  }
  if (outcome === "incomplete_sources_inaccessible" && reason) {
    return {
      ...base, kind: "incomplete", tone: "warn",
      headline: reason.label,
      detail: `${reason.detail}${reasonSource(reason)} ${NOT_A_ZERO}${leads}`,
      reasons: reasons.length ? reasons : [reason.detail],
    };
  }
  if (outcome === "incomplete_sources_inaccessible") {
    return {
      ...base, kind: "incomplete", tone: "warn",
      headline: "Job discovery incomplete",
      detail: `${sourcesUnreadable(ledger)
        ? "Some sources refused or could not be read."
        : "No source the company controls confirmed an open role."} ${NOT_A_ZERO}${leads}`,
      reasons: reasons.length ? reasons : ["No source confirmed an open role."],
    };
  }
  if (outcome === "no_open_jobs_found" && signal === "none") {
    return {
      ...base, kind: "none", tone: "neutral",
      headline: "No open roles",
      detail: `${input.job_discovery_method === "ats"
        ? "The company's own job board was read and lists no open roles."
        : "The company's own careers page was read and lists no open roles."}${leads}`,
    };
  }
  if (outcome === "no_open_jobs_found") {
    return {
      ...base, kind: "not_found", tone: "neutral",
      headline: "No open roles found",
      detail: "Every source that could be checked answered and none showed an open role, but none of the " +
        `company's own sources says it has none. ${NOT_A_ZERO}${leads}`,
    };
  }
  // A run from before outcomes were recorded: say only what the signal itself says.
  if (signal === "none") {
    return {
      ...base, kind: "none_legacy", tone: "neutral",
      headline: "No open roles",
      detail: `A source of the company's own was read and lists no open roles.${leads}`,
    };
  }
  if (reason) {
    // An older run's ledger said nothing, but the stored detection record can still say why.
    return {
      ...base, kind: "unknown_legacy", tone: "warn",
      headline: reason.label,
      detail: `${reason.detail}${reasonSource(reason)}${SAYS_WHETHER_HIRING.has(reason.code) ? "" : ` ${NOT_A_ZERO}`}${leads}`,
    };
  }
  return {
    ...base, kind: "unknown_legacy", tone: "warn",
    headline: "Job data unavailable",
    detail: `No source gave a confirmed answer, and this run did not record why. ${NOT_A_ZERO}${leads}`,
  };
}

/** The ATS chip's tooltip on a company with no board and no confirmed job signal. */
export const ATS_UNKNOWN_TITLE =
  "No job board (ATS) was identified for this company and no confirmed job signal came from another source. " +
  "That does not show the company has no ATS or no open roles; see the job discovery status below.";

// --------------------------------------------------------------------------
// run level
// --------------------------------------------------------------------------

const VERIFIED_OUTCOMES: JobDiscoveryOutcome[] = ["verified_ats", "verified_careers_page", "verified_grounded_search"];
const VERIFIED_VIA: Record<string, string> = {
  verified_ats: "job board",
  verified_careers_page: "careers pages",
  verified_grounded_search: "web search",
};

/** One sentence on how companies' job discovery concluded, or null when the run recorded none. */
export function describeJobDiscoveryRun(
  outcomes: Record<string, number> | undefined | null,
  unverifiedLeads?: number,
): string | null {
  if (!outcomes) return null;
  const n = (key: string) => count(outcomes[key]);
  const verified = VERIFIED_OUTCOMES.reduce((sum, key) => sum + n(key), 0);
  const parts: string[] = [];
  if (verified) {
    const via = VERIFIED_OUTCOMES.filter((key) => n(key)).map((key) => `${n(key)} via ${VERIFIED_VIA[key]}`);
    parts.push(`${verified} with verified open roles (${via.join(", ")})`);
  }
  if (n("no_open_jobs_found")) parts.push(`${n("no_open_jobs_found")} with no open roles found`);
  if (n("incomplete_sources_inaccessible")) {
    parts.push(`${n("incomplete_sources_inaccessible")} incomplete (no open role confirmed; a source may have been unreadable or the web search not run)`);
  }
  if (n("failed_technical_error")) parts.push(`${n("failed_technical_error")} failed with a technical error`);
  if (!parts.length) return null;
  const leads = count(unverifiedLeads);
  return `Job discovery: ${parts.join("; ")}.` +
    (leads ? ` ${plural(leads, "unverified lead")} kept for reference, not counted.` : "");
}

/** Why companies lack a confirmed job signal, split by cause; empty when the run recorded no outcomes. */
export function describeUnconfirmedCauses(outcomes: Record<string, number> | undefined | null): string {
  if (!outcomes) return "";
  const causes: string[] = [];
  const add = (n: unknown, text: string) => {
    if (count(n)) causes.push(`${count(n)} ${text}`);
  };
  add(outcomes.incomplete_sources_inaccessible, "where no open role was confirmed and a source may have been unreadable or a web search not run");
  add(outcomes.no_open_jobs_found, "where nothing was found");
  add(outcomes.failed_technical_error, "with a technical error");
  return causes.length ? ` (${causes.join(", ")})` : "";
}

// --------------------------------------------------------------------------
// where an opening came from, and what its link is
//
// Every posting keeps its own provenance (source, ats_provider, and the validation record's
// discovered_via). These are the names a person is shown. They match
// Research_Agent/src/csg/job_display.py (a Python test fails on drift).
// --------------------------------------------------------------------------

export const PROVIDER_NAME: Record<string, string> = {
  greenhouse: "Greenhouse",
  lever: "Lever",
  ashby: "Ashby",
  workday: "Workday",
  smartrecruiters: "SmartRecruiters",
  workable: "Workable",
  bamboohr: "BambooHR",
  rippling: "Rippling",
  oracle: "Oracle Recruiting",
  ukg: "UKG Pro Recruiting",
  recruitee: "Recruitee",
  breezy: "Breezy",
  adp: "ADP Workforce Now",
  gem: "Gem",
  jazzhr: "JazzHR",
  trinet: "TriNet Hire",
  pinpoint: "Pinpoint",
  applicantpro: "ApplicantPro",
  paylocity: "Paylocity",
};
export const CAREERS_PAGE_LABEL = "Careers page";
export const GOOGLE_SEARCH_LABEL = "Google Search";
export const RESEARCH_LEAD_LABEL = "Research lead";

export function providerName(provider: string | null | undefined): string | null {
  if (!provider) return null;
  return PROVIDER_NAME[provider.toLowerCase()] ?? provider.replace(/^./, (c) => c.toUpperCase());
}

/** Where a company's open roles were found, or null when nothing was found. */
export function discoverySourceLabel(
  atsProvider: string | null | undefined,
  method: string | null | undefined,
): string | null {
  if (atsProvider) return providerName(atsProvider);
  if (method === "careers_page") return CAREERS_PAGE_LABEL;
  if (method === "web_search") return GOOGLE_SEARCH_LABEL;
  return null;
}

/** A job board detection saw but could not confirm as the company's. A label for a person to read:
 *  it is never the company's ATS, is never counted and changes no job data. */
export interface AtsCandidate {
  label: string;
  title: string;
}

const CANDIDATE_STATE_TITLE: Record<string, string> = {
  unproven_openings:
    "A board with this name lists openings, but nothing shows it belongs to this company, so none were counted.",
  cited_empty: "Research cited a board at this address; it lists no openings now, so nothing was counted.",
  cited_unproven: "Research cited a board at this address, but nothing shows it is this company's, so nothing was counted.",
  unreachable: "The company's pages point to this board, but it could not be read (refused, throttled or unavailable).",
  rejected: "The company's pages point to this board, but it answered our request with an error, so it could not be read.",
  ambiguous:
    "The company's careers page links more than one board from this vendor, and such a board's address names no company, " +
    "so none could be shown to be this company's and nothing was counted.",
};

/** `research_outcomes._ats_detection.ats_candidate`, when there is one and the company has no ATS recorded;
 *  else the unsupported job-board vendor its careers page links (`ats_vendor_hint`), said as that. */
export function atsCandidate(input: {
  ats_provider?: string | null;
  research_outcomes?: Record<string, unknown> | null;
  /** The API's read-time view of the stored record; it also explains records saved before a vendor or a cited
   *  board was recognised. When it is present it is used instead of reading the raw record here. */
  job_source_status?: JobSourceStatus | null;
}): AtsCandidate | null {
  if (input.ats_provider) return null;
  const record = input.job_source_status
    ? { ats_candidate: input.job_source_status.candidate, ats_vendor_hint: input.job_source_status.vendor }
    : input.research_outcomes?._ats_detection;
  const raw = record && typeof record === "object" ? (record as Record<string, unknown>).ats_candidate : null;
  if (!raw || typeof raw !== "object") {
    const hint = record && typeof record === "object" ? (record as Record<string, unknown>).ats_vendor_hint : null;
    const vendor = hint && typeof hint === "object" ? (hint as Record<string, unknown>).vendor : null;
    if (typeof vendor !== "string" || !vendor) return null;
    if (hint && (hint as Record<string, unknown>).readable === true) {
      // A board Research reads now, on a company nobody has re-checked since: not "not supported".
      return {
        label: `${vendor} (not yet re-checked)`,
        title: `The company's careers page links a ${vendor} job board that Research can read now, but this company ` +
          `was last checked before that. Re-detecting it (csg redetect-ats) will read the board; nothing is counted until then. ${NOT_A_ZERO}`,
      };
    }
    return {
      label: `${vendor} (not supported)`,
      title: `The company's careers page links a ${vendor} job board. Research cannot read that kind of board yet, ` +
        `so no openings were counted. ${NOT_A_ZERO}`,
    };
  }
  const candidate = raw as Record<string, unknown>;
  const name = providerName(typeof candidate.provider === "string" ? candidate.provider : null);
  if (!name) return null;
  const state = typeof candidate.state === "string" ? candidate.state : "";
  return {
    label: `${name} (unconfirmed)`,
    title: `${CANDIDATE_STATE_TITLE[state] ?? "Seen, but not confirmed as this company's board."} ${NOT_A_ZERO}`,
  };
}

/** What the ATS chip of a company with no ATS and no confirmed job signal says: the API's reason when it sent one
 *  ("Careers page blocked (403)", "ATS board ownership unconfirmed (Lever)", "ATS not identified", ...); from an
 *  older API, the source that refused or could not be shown, else the vendor or board its pages show, else that
 *  nothing identified one. */
export function unknownAtsChip(input: {
  ats_provider?: string | null;
  research_outcomes?: Record<string, unknown> | null;
  job_source_status?: JobSourceStatus | null;
}): { label: string; title: string } {
  const reason = input.ats_provider ? null : input.job_source_status?.reasons?.ats;
  if (reason) return reasonChip(reason);
  const access = input.job_source_status?.access;
  if (access) return sourceAccessChip(access);
  const candidate = atsCandidate(input);
  return candidate ?? { label: "ATS unknown", title: ATS_UNKNOWN_TITLE };
}

export type UrlKind = "job" | "listing" | "none";

export interface PostingLike {
  source: "ats" | "careers_page" | "web_search";
  ats_provider: string | null;
  external_id: string;
  title?: string;
  url: string | null;
  raw?: Record<string, unknown> | null;
  /** Set by Research (job_display.py); derived here for an older Research that does not send them. */
  source_label?: string;
  url_kind?: UrlKind;
}

function foundVia(posting: PostingLike): string | undefined {
  const validation = posting.raw?._csg_validation;
  const via = validation && typeof validation === "object" ? (validation as Record<string, unknown>).discovered_via : undefined;
  return typeof via === "string" ? via : undefined;
}

/** The source the opening was actually found through, not where it happens to be stored. */
export function postingSourceLabel(posting: PostingLike): string {
  if (posting.source_label) return posting.source_label;
  if (posting.source === "ats") return providerName(posting.ats_provider) ?? "Job board";
  const via = foundVia(posting);
  if (via === "grounded_search") return GOOGLE_SEARCH_LABEL;
  if (posting.source === "web_search") return via === undefined || via === "research_stage" ? RESEARCH_LEAD_LABEL : GOOGLE_SEARCH_LABEL;
  return CAREERS_PAGE_LABEL;
}

/** Whether the address is the opening's own page or only a page that lists openings. */
export function postingUrlKind(posting: PostingLike): UrlKind {
  if (posting.url_kind) return posting.url_kind;
  if (!posting.url || !/^https?:\/\//i.test(posting.url)) return "none";
  if (posting.source === "ats") return "job";
  if (posting.external_id.startsWith("entry:")) return "listing";
  if (posting.external_id.startsWith("research:") || posting.external_id.startsWith("search:")) return "listing";
  return "job";
}
