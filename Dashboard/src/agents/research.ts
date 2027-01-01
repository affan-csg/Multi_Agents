/** Typed client for the Research Agent's API. Ported from
 *  Research_Agent/frontend/src/api.ts -- same request/response shapes, since
 *  it talks to the exact same FastAPI backend (unmodified). Kept as its own
 *  module (not shared code) so each agent's client can evolve independently
 *  as that agent's API changes. */

import { agentBaseUrl } from "./registry";
import { withToken } from "../auth";
import type { ProspectDeletePlan, ProspectDeleteResult } from "./outreach";

const BASE = agentBaseUrl("research");

export interface ProvenanceValue<T> {
  value: T;
  source?: string;
  url?: string | null;
  fetched_at?: string | null;
  method?: "reported" | "estimated" | "unknown";
  confidence?: "high" | "medium" | "low";
  /** A headcount source states a band; `value` is then only its lower bound. */
  range?: { min: number; max: number | null; text?: string } | null;
}

export { sizeText } from "./size";

export interface EnrichmentCompanySummary {
  status: "complete" | "complete_with_gaps" | "partial" | "needs_review" | "research_incomplete" | "failed";
  missing_fields: Record<string, string>;
  blocking_fields: Record<string, string>;
  review_fields?: Record<string, string>;
  failure_reason?: string;
}

export interface CompanyRunOutcome {
  domain: string;
  outcome: "duplicate" | "scored" | "disqualified" | "skipped" | "failed";
  reason: string;
  matched_by?: "domain" | "name";
  error?: string;
  job_data_available?: boolean;
  job_data_reason?: string | null;
  /** How job discovery concluded (see jobDiscovery.ts); absent on runs that predate it. */
  job_discovery_outcome?: string | null;
  /** Stored postings no employer source confirmed (kept, never counted). */
  unverified_postings?: number;
  job_discovery_method?: "ats" | "careers_page" | "web_search" | "unknown" | null;
  hiring_signal?: "confirmed" | "none" | "unknown" | null;
  posting_count?: number;
}

export type DiscoveryStopReason =
  | "target_reached" | "exhausted" | "round_limit" | "provider_error" | "no_results" | "single_pass";

export interface ExcludedBeforeDiscovery {
  /** A company already researched in this run's state, whether or not it was qualified. */
  researched_in_state?: number;
  /** A company with no known state that this same region's search already surfaced. Not a claim about its state. */
  same_search_unlocated?: number;
  /** Found by this run's own region in an earlier run, wherever its headquarters turned out to be. */
  researched_in_region?: number;
  /** A second record of a company this run's search already returned (same domain, alias or name). */
  same_company_in_batch?: number;
  /** Headquartered outside the states this run covers, by its own site or its stored research; named in
   *  `left_out_by_location`. It stays available to a run of its own region. */
  out_of_region?: number;
  /** Nothing could confirm a headquarters in the run's states, on its own site or in a look-up; also named in
   *  `left_out_by_location` (basis "unconfirmed"). Nothing is stored for it, so a later run may find it again. */
  headquarters_unconfirmed?: number;
  /** Not a technology company and no opening that could make it a prospect, or an IT services firm; named in
   *  `left_out_by_fit`. Nothing is stored for it. */
  unsuitable?: number;
  /** Qualified in any earlier run, suppressed or disqualified. */
  settled?: number;
}

export interface RunResult {
  run_id: string;
  companies: number;
  suppressed: number;
  /** Companies whose ATS detection found no board. null = unavailable: a restarted run skipped
   *  companies whose detection result was never saved, so the count is not known and is never
   *  estimated (see no_ats_unavailable). */
  no_ats: number | null;
  /** How many companies' detection result could not be recovered (only after a restart). */
  no_ats_unavailable?: number;
  ats_found: number;
  no_reqs: number;
  /** Every posting stored: verified openings plus unverified leads. */
  reqs_fetched: number;
  /** Of those, openings confirmed current on the employer's own source (the ones scoring counts). */
  reqs_verified?: number;
  /** Of those, leads no employer source confirmed: kept for reference, never counted or scored. */
  reqs_unverified?: number;
  disqualified: number;
  scored: number;
  tiers: Record<string, number>;
  dq_reasons: Record<string, number>;
  detected_by: Record<string, number>;
  providers: Record<string, number>;
  /** Counts by which job-discovery method actually produced each company's
   *  signal ('ats' | 'careers_page' | 'web_search' | 'unknown') -- see
   *  Research_Agent's jobs_discovery.py. Answers "was any job signal found"
   *  more completely than no_ats/ats_found, which only ever meant "was an
   *  ATS board found". */
  job_discovery_methods?: Record<string, number>;
  /** Companies with no confirmed job signal -- UNKNOWN, not a confirmed zero (see
   *  job_discovery_outcomes for why). Distinct from no_reqs (a source WAS read, it
   *  just had zero postings). */
  hiring_signal_unknown?: number;
  /** How job discovery concluded, by company: verified_ats, verified_careers_page,
   *  verified_grounded_search, no_open_jobs_found, incomplete_sources_inaccessible,
   *  failed_technical_error. Keeps "a source could not be read" apart from "no jobs". */
  job_discovery_outcomes?: Record<string, number>;
  region?: string;
  discovered?: number;
  enriched?: number;
  enrich_skipped?: number;
  enrich_failures?: Record<string, number>;
  enrich_partial?: number;
  enrich_needs_review?: number;
  enrich_complete_with_gaps?: number;
  enrich_research_incomplete?: number;
  enrichment_summary?: Record<string, EnrichmentCompanySummary>;
  exports?: Record<string, string>;
  qualify?: { qualified: number; skipped: number; errors: number; error_details: Record<string, string> } | { error: string } | null;
  contacts?: { found: number; skipped: number; errors: number; contacts_saved: number; error_details: Record<string, string> } | { error: string } | null;
  auto_qualify_top_n?: number;
  /** "A" / "AB" / "ABC" when the run selected by tier; null or absent for a count. */
  auto_qualify_tiers?: "A" | "AB" | "ABC" | null;
  auto_qualify_skipped_tier?: number;
  /** Companies left out of the selection (headquartered outside the run's region, a missing stored record), with the reasons. */
  held_for_review?: Record<string, HandoffReason[]>;
  /** Top-N companies that advanced although a readiness check found something. Informational. */
  advanced_with_notes?: Record<string, HandoffReason[]>;
  /** The run's Top-N selection, in rank order: the only companies qualified, looked up and handed to Outreach. */
  advanced_domains?: string[] | null;
  /** How many of the selected companies are in each tier. `tiers` counts everything scored, so it can be higher. */
  selected_tier_counts?: Record<string, number>;
  /** Selected companies with no usable contact email: saved, not handed over. */
  needs_contact?: string[];
  /** Tier A/B companies ranked below the cap: kept in the results, not advanced. */
  not_advanced_beyond_cap?: string[];
  /** Scores saved without a recorded input snapshot. */
  lineage_missing?: number;
  qualification_failure_count?: number;
  qualification_failure_reasons?: Record<string, number>;
  duplicates_existing?: number;
  /** New companies this run was asked to find. */
  discovery_target?: number;
  /** Eligible new companies that entered this run's research, to read against `discovery_target`. */
  eligible_found?: number;
  /** `discovery_target - eligible_found`, never negative. */
  discovery_shortfall?: number;
  discovery_rounds?: number;
  /** Why the search stopped. Absent on runs that predate top-up discovery. */
  discovery_stop_reason?: DiscoveryStopReason | null;
  /** True when several searches in a row found nothing new for the region. */
  discovery_exhausted?: boolean;
  discovery_error?: string | null;
  /** Candidates left out before research because they were already researched. */
  excluded_before_discovery?: ExcludedBeforeDiscovery;
  /** Companies only research itself placed outside the region: not counted toward the target, replaced while the
   *  search still found others, and kept for their own region. */
  outside_after_research?: { domain: string; name?: string | null; reason?: string }[];
  /** Present when Serper was set to find the companies (RESEARCH_DISCOVERY_PROVIDER): what it read and left out,
   *  why Google was asked as well, or why Serper was not used at all. */
  discovery_search?: {
    provider?: string; names?: number; websites?: number; left_out_it_services?: number;
    left_out_not_a_company?: number; left_out_closed?: number; left_out_no_website?: number;
    google_asked_because?: string; serper_not_used?: string;
  };
  /** Companies left out before research because of where they are headquartered, and what says so. */
  left_out_by_location?: { domain: string; name?: string | null; reason?: string; url?: string; excerpt?: string; basis?: string }[];
  /** Companies left out before research because CSG could not sell to them, and why. */
  left_out_by_fit?: { domain: string; name?: string | null; code?: string; reason?: string; url?: string; excerpt?: string }[];
  /** Eligible companies that matched a stored company with no known state. */
  unlocated_matches?: number;
  existing_matches?: Array<{ domain: string; matched_by: "domain" | "name" }>;
  company_outcomes?: CompanyRunOutcome[];
  scoring_failures?: number;
}

export interface HandoffReason {
  code: string;
  detail: string;
}

export interface Region {
  key: string;
  label: string;
  states: string[];
  hubs: string[];
}

export interface RegionOptions {
  active: string;
  regions: Region[];
  icp: {
    profile: string | null;
    size_band: [number, number];
    revenue_min: number | null;
    practice_areas: string[];
  };
}

export interface DiscoverRequest {
  region?: string | null;
  limit?: number;
  use_cache?: boolean;
  label?: string | null;
  /** How many Tier A/B companies advance. Never sent together with `auto_qualify_tiers`. */
  auto_qualify_top?: number | null;
  /** Every Tier A ("A"), Tier A and B ("AB") or Tier A, B and C ("ABC") company advances, with no count. */
  auto_qualify_tiers?: "A" | "AB" | "ABC" | null;
}

export interface JobSnapshot {
  job_id: string;
  kind: "discover" | "qualify" | "contacts" | "advance";
  run_id: string | null;
  status: "pending" | "running" | "done" | "error" | "cancelled" | "quota_blocked";
  done: number;
  total: number;
  current_domain: string | null;
  result: RunResult | Record<string, unknown> | null;
  error: string | null;
  quota_blocked_until?: string | null;
  /** Server row version; lets the monitor discard out-of-order snapshots. */
  updated_at?: string | null;
}

export interface RunSummary {
  run_id: string;
  label: string | null;
  started_at: string;
  finished_at: string | null;
  profile: string | null;
  seed_count: number | null;
  notes: string | null;
  /** Companies this run scored with no ATS board and no firmographics --
   *  the signature of every provider being exhausted for them. Resume is
   *  only meaningful (and only shown in the UI) when this is > 0. */
  stalled_count: number;
  qualification_failure_count?: number;
  qualification_failure_reasons?: Record<string, number>;
}

export interface ScoredCompany {
  domain: string;
  run_id: string;
  score: number;
  tier: string;
  dimensions: Record<string, number>;
  explanation: string[];
  metrics: Record<string, unknown>;
  scored_at: string;
  /** True when this run found a company that already existed -- it is listed
   *  here but was not re-created, re-scored, or handed to Outreach. */
  existing_match?: boolean;
  matched_from_run?: string | null;
  /** The run selected this company but it has no usable contact email, so it is
   *  not handed to Outreach. */
  needs_contact?: boolean;
  name: string | null;
  employee_count: ProvenanceValue<number> | null;
  revenue: ProvenanceValue<string> | null;
  funding: ProvenanceValue<string> | null;
  industry: string | null;
  description: string | null;
  region: string | null;
  ats_provider: string | null;
  ats_token: string | null;
  /** How this company's job signal was found -- see Research_Agent's
   *  jobs_discovery.py: 'ats' | 'careers_page' | 'web_search' | 'unknown'. */
  job_discovery_method?: "ats" | "careers_page" | "web_search" | "unknown" | null;
  /** 'confirmed' | 'none' | 'unknown' -- whether metrics.req_count == 0 means a
   *  source of the company's own was actually read and found empty ('none'), or no source gave
   *  a confirmed answer (blocked, not searched, nothing found: 'unknown').
   *  'unknown' must never be displayed or treated the same as a confirmed
   *  zero -- see Research_Agent's models.HiringSignal. */
  hiring_signal?: "confirmed" | "none" | "unknown" | null;
  research_assessment?: CompanyResearchAssessmentSummary | null;
  /** Why there is no confirmed ATS (`ats`) or no confirmed open role (`jobs`), from the stored evidence
   *  (Research_Agent csg/source_access.py `explain`). Absent from an older Research, and null when there is
   *  nothing to explain or the evidence could not be read. */
  job_source_reason?: JobSourceReasons | null;
}

export type AssessmentEvidenceStatus = "verified" | "inferred" | "unavailable";
export type AssessmentMembership = "match" | "no_match" | "unknown" | "conflicted";
export type AssessmentHiringModel = "onshore" | "nearshore" | "offshore";
export type AssessmentOpenness = "open" | "not_open" | "mixed" | "unknown";
export type ResearchReadiness =
  | "unverified_pipeline"
  | "contact_enrichment_pending"
  | "fully_researched"
  | "rejected";

export interface CompanyEvidence {
  evidence_id: string;
  criterion: string;
  subject: string | null;
  claim: Record<string, unknown>;
  evidence_status: AssessmentEvidenceStatus;
  confidence: "high" | "medium" | "low";
  source_name: string | null;
  source_type: string | null;
  source_url: string | null;
  source_published_at: string | null;
  retrieved_at: string | null;
  excerpt: string | null;
  conflict_group: string | null;
  unavailable_reason: string | null;
}

export interface CompanyResearchEvidence {
  evidence_key?: string;
  field?: string;
  claim?: Record<string, unknown>;
  source_url?: string | null;
  excerpt?: string | null;
  evidence_type?: string;
  confidence?: string;
  criterion?: string;
  informational?: boolean;
  source_tier?: number;
  retrieved_at?: string;
  verification_method?: string;
}

export interface CompanyResearchAssessmentSummary {
  assessment_id: string;
  domain: string;
  assessment_version: number;
  schema_version: number;
  source_run_id: string | null;
  readiness_status: ResearchReadiness;
  assessed_at: string;
  category_assessments: Array<{
    category: "startup" | "smb" | "system_integrator";
    membership: AssessmentMembership;
    evidence_status: AssessmentEvidenceStatus;
    evidence_ids: string[];
  }>;
  hiring_model_assessments: Array<{
    model: AssessmentHiringModel;
    regional_hiring: AssessmentOpenness;
    regional_hiring_evidence_status: AssessmentEvidenceStatus;
    regional_hiring_evidence_ids: string[];
    openness: AssessmentOpenness;
    evidence_status: AssessmentEvidenceStatus;
    confidence: "high" | "medium" | "low" | null;
    evidence_ids: string[];
  }>;
}

export interface CompanyResearchAssessment extends CompanyResearchAssessmentSummary {
  prospecting_disposition: string;
  rejection_reason: string | null;
  criteria_assessments: Array<{
    criterion: string;
    result: "met" | "not_met" | "unknown";
    evidence_ids: string[];
    notes: string | null;
  }>;
  decision_makers: Array<{
    decision_maker_id: string;
    name: string;
    title: string;
    persona: string;
    linkedin_validation: string;
    official_site_validation: string;
    linkedin_evidence_ids: string[];
    official_site_evidence_ids: string[];
    evidence_ids: string[];
    hunter_outcome: "valid" | "invalid" | "accept_all" | "not_found" | "unverified" | null;
    hunter_email: string | null;
    hunter_checked_at: string | null;
  }>;
  evidence: CompanyEvidence[];
}

export interface ResearchDossierSource {
  url: string;
  title?: string | null;
  source_tier?: number | null;
  source_tier_label?: string | null;
  count?: number;
}

/** One source behind a fact. A page passage was read from the cited page; a
 *  grounding statement is the search provider's own sentence and is not a quotation. */
export interface FactReference {
  publisher: string | null;
  publisher_kind: string;
  publisher_kind_label: string;
  tier: number | null;
  url: string | null;
  page_passage: string | null;
  grounding_statement: string | null;
  published?: string | null;
  updated?: string | null;
  read_at?: string | null;
  reported_by?: "company_reported" | "independently_reported";
  page_read: boolean;
  check_result?: string | null;
  currency?: string | null;
  reason?: string | null;
}

export interface HiringSignals {
  postings: { active: number; uncertain: number; closed: number };
  open_roles: number;
  functions: { function: string; open_roles: number; roles: { title: string; location?: string | null; url?: string | null; read_at?: string | null }[] }[];
  seniority: Record<string, number>;
  contract_or_temporary_roles: number;
  potential_practice_areas: { area: string; open_roles: number }[];
  external_staffing_stated: { title: string; url?: string | null; sentence: string }[];
  staffing_need: string;
  note: string;
}

export interface ResearchDossierEntry {
  attribution?: "corroborated" | "independently_reported" | "company_reported" | "none";
  attribution_label?: string;
  references?: FactReference[];
  field: string;
  label: string;
  section: string;
  status: string;
  status_label?: string;
  tone?: string;
  value?: unknown;
  display?: string | null;
  reason?: string | null;
  source_url?: string | null;
  excerpt?: string | null;
  source_tier?: number | null;
  source_tier_label?: string | null;
  confidence?: string | null;
  retrieved_at?: string | null;
  evidence_count?: number;
  claims?: unknown[];
  conflicts?: unknown[];
  superseded?: unknown[];
  conflict?: boolean;
  people?: unknown[];
  [key: string]: unknown;
}

export interface ResearchDossierSection {
  id: string;
  title: string;
  subtitle?: string;
  entries: ResearchDossierEntry[];
  coverage?: {
    considered: number; verified: number; unverified?: number; unavailable: number;
    not_applicable: number; conflicting: number;
  };
}

export interface ResearchDossierConflict {
  field: string;
  label?: string;
  current?: unknown;
  candidates?: unknown[];
  [key: string]: unknown;
}

export interface ResearchDossier {
  domain: string;
  name: string | null;
  version: string;
  generated_at: string;
  sections: ResearchDossierSection[];
  completeness: {
    summary_status?: string | null;
    core_counts?: Record<string, number> | null;
    depth_counts?: Record<string, number> | null;
    verified_fields?: Record<string, string>;
    carried_fields?: Record<string, string>;
    hint_fields?: Record<string, string>;
    coverage?: ResearchDossierSection["coverage"];
    request_version?: string | null;
    research_stages?: string[];
    stage_failures?: Record<string, string>;
  };
  quality: {
    groups?: Record<string, unknown[]>;
    conflicts?: unknown[];
    reconciliation?: Record<string, number>;
    evidence_items?: number;
    site_status?: string | null;
  };
  sources: ResearchDossierSource[];
  hiring_signals?: HiringSignals;
  conflicts: ResearchDossierConflict[];
  limitations: string[];
  counts: { sections: number; facts: number; verified: number; conflicting: number; sources: number };
}

export interface ResearchDossierSummary {
  version?: string;
  generated_at?: string;
  counts?: ResearchDossier["counts"];
  coverage?: ResearchDossierSection["coverage"];
  conflicts?: number;
  limitations?: string[];
}

/** A value the provider returned that is not stored on the company. Shown like any found value. */
export interface OutcomeCandidate {
  value?: unknown;
  source_url?: string | null;
  excerpt?: string | null;
  reason?: string | null;
  reason_code?: string;
  /** False when the reply was not shaped like the field at all, so there is no value to show. */
  shape_valid?: boolean;
  verification?: { result?: string; reason?: string } | null;
}

/** Why a company's job sources could not be read (Research_Agent csg/source_access.py), worked out from the
 *  stored detection record each time the company is shown. Never a verdict on the company: a blocked source
 *  is one to review by hand or try again, not "no careers page" and not "no open roles". */
export type SourceAccessStatus =
  | "blocked_403" | "rate_limited_429" | "access_denied" | "javascript_required" | "source_unavailable";

export interface SourceAccessFinding {
  status: SourceAccessStatus;
  label: string;
  kind: "careers_page" | "job_board";
  /** The affected address (or a board name when a board has no address). */
  url: string;
  urls: string[];
  http_status: number | null;
  reason: string;
}

export interface SourceAccess extends SourceAccessFinding {
  sources: SourceAccessFinding[];
  /** Pages never requested because their host was already refusing us this run. */
  requests_skipped: number;
  manual_review: boolean;
  next_step: string;
  /** The service in front of a site that refused us (Cloudflare, Akamai, ...), when its refusal page names one. */
  protection?: string;
  /** When a refused or throttled source may be asked again (UTC, ISO); absent when the record has no time. */
  retry_after?: string;
}

/** One reason, said from the stored record and nothing else. */
export type JobSourceReasonCode =
  | "blocked_403" | "rate_limited_429" | "access_denied" | "javascript_required" | "source_unavailable"
  | "ats_not_identified" | "unsupported_ats" | "ats_not_rechecked" | "ats_found_on_recheck"
  | "board_ownership_unconfirmed" | "board_found_no_openings" | "roles_found_on_recheck"
  | "no_careers_page" | "no_open_positions" | "no_open_positions_unconfirmed" | "listings_unverified"
  | "technical_error" | "not_determined";

export interface JobSourceReason {
  code: JobSourceReasonCode;
  /** What to show ("Careers page blocked (403)", "ATS board ownership unconfirmed (Lever)", ...). */
  label: string;
  detail: string;
  /** The stored address and HTTP status the reason rests on, when the record has them. */
  url: string | null;
  http_status: number | null;
  /** True when a source could not be read; false when it was read and showed no ATS or no jobs. */
  inaccessible: boolean;
  provider?: string;
}

export interface JobSourceReasons {
  ats: JobSourceReason | null;
  jobs: JobSourceReason | null;
}

export interface JobSourceStatus {
  /** Absent from an older Research. */
  reasons?: JobSourceReasons;
  access: SourceAccess | null;
  /** A job-board vendor the company's pages link that Research cannot read (never an ATS). */
  vendor: { vendor: string; host?: string; url?: string; page?: string; readable?: boolean } | null;
  /** A board seen but not confirmed as the company's (never an ATS, never counted). */
  candidate: {
    provider?: string | null; token?: string | null; state?: string; listed?: number;
    /** A page that linked several boards of one vendor: which is the company's cannot be told. */
    boards?: string[]; page?: string;
  } | null;
}

/** A Hunter call that succeeds is not a contact found: this says what the stored contacts actually amount to. */
export type ContactDiscoveryStatus =
  | "verified_suitable" | "suitable_unverified" | "roles_unknown" | "unsuitable_only" | "none_found";

export interface ContactDiscovery {
  discovery_status: ContactDiscoveryStatus;
  suitable: boolean;
  suitable_count: number;
  verified_count: number;
  contact_count: number;
  best?: { name: string | null; position: string | null; verification: string | null };
  searches_90d: number;
  last_searched_at: string | null;
  full_lookup_at: string | null;
  /** What to do next, in words. */
  next_action: string;
}

export interface CompanyDetail {
  /** Accepted fields and whether their evidence supports them. Absent from an older Research. */
  field_support?: Record<string, boolean>;
  /** Absent from an older Research. */
  job_source_status?: JobSourceStatus;
  company: {
    domain: string;
    name: string | null;
    website?: ProvenanceValue<string> | null;
    headquarters?: ProvenanceValue<{ city?: string; state?: string; country?: string }> | null;
    company_type?: ProvenanceValue<string> | null;
    /** What the company does (Cybersecurity, SaaS, AI/ML, ...). Separate from
     *  company_type, which is ownership/maturity. */
    business_category?: ProvenanceValue<string> | null;
    research_evidence?: CompanyResearchEvidence[];
    research_outcomes?: Record<string, {
      status?: "not_searched" | "not_returned" | "searched_but_not_found" | "found_but_rejected"
        | "accepted_and_mapped" | "carried_forward" | "discovery_hint_unverified"
        | "complete" | "complete_with_gaps" | "partial" | "needs_review" | "failed"
        | "not_applicable" | "ok" | "error" | "timeout";
      criterion?: string;
      checked_at?: string;
      reason?: string;
      reason_code?: string;
      /** Set on depth fields and fields read from a page. */
      value?: unknown;
      /** How the value was established: grounded (absent), page_verified,
       *  official_site_fetch or model_reported. All are shown as Verified. */
      verification?: string;
      candidate?: OutcomeCandidate;
      note?: string;
      discovery_hint?: string;
      verified_fields?: Record<string, string>;
      carried_fields?: Record<string, string>;
      hint_fields?: Record<string, string>;
      counts?: {
        verified?: number;
        model_reported?: number;
        carried_forward?: number;
        discovery_hints?: number;
        searched_but_not_found?: number;
        found_but_rejected?: number;
        blocking?: number;
      };
      evidence_keys?: string[];
      /** Stage progress of firmographic research: stages run, the ones that
       *  failed, and the ones an earlier attempt already paid for. */
      research_stages?: string[];
      stage_failures?: Record<string, string>;
      resumed_stages?: string[];
      stage_metrics?: Array<{
        stage?: string;
        calls?: number;
        reason?: string | null;
        elapsed_ms?: number;
        reused?: boolean;
      }>;
      missing_fields?: Record<string, string>;
      review_fields?: Record<string, string>;
      blocking_fields?: Record<string, string>;
      failure_reason?: string;
      missing?: string[];
      /** Additive operational metadata (official-site profiler/grounding). */
      extractor?: string;
      careers_url?: string;
      job_link_count?: number;
      technologies?: string[];
      pages?: Array<{ url: string; status: string | number; kind?: string }>;
      fields?: Record<string, string>;
      available?: boolean;
      source?: string;
      error?: string;
      [key: string]: unknown;
    }>;
    employee_count: ProvenanceValue<number> | null;
    revenue: ProvenanceValue<string> | null;
    funding: ProvenanceValue<string> | null;
    industry: string | null;
    description: string | null;
    region: string | null;
    hq_state: string | null;
    ats_provider: string | null;
    ats_token: string | null;
    ats_detected_by: string | null;
    careers_url: string | null;
    status: string;
    dq_reason: string | null;
    /** How this company's job signal was found -- see Research_Agent's
     *  jobs_discovery.py: 'ats' | 'careers_page' | 'web_search' | 'unknown'.
     *  'unknown' means no confirmed answer was found (sources blocked, a search not run, or nothing
     *  found), NOT a confirmed zero. */
    job_discovery_method: "ats" | "careers_page" | "web_search" | "unknown" | null;
    job_source: string | null;
    hiring_signal: "confirmed" | "none" | "unknown" | null;
    job_discovery_notes: string | null;
  };
  score: ScoredCompany | null;
  postings: Array<{
    domain: string;
    ats_provider: string | null;
    source: "ats" | "careers_page" | "web_search";
    external_id: string;
    title: string;
    location: string | null;
    department: string | null;
    employment_type: string | null;
    url: string | null;
    posted_at: string | null;
    description: string;
    delivery_fit: string | null;
    practice_area: string | null;
    /** Provenance Research keeps on every posting (validation record, discovered_via, source_job_id ...). */
    raw?: Record<string, unknown> | null;
    /** Set by Research (job_display.py): where it was found, and whether `url` is the opening's own
     *  page or only a page that lists openings. Older Research versions do not send them. */
    source_label?: string;
    url_kind?: "job" | "listing" | "none";
  }>;
  qualification: {
    pain_summary: string;
    recommended_angle: string;
    model: string;
    qualified_at: string;
  } | null;
  /** Latest qualification attempt for this company+run, success or failure --
   *  null only when qualification was never attempted at all. Lets the UI
   *  distinguish "not qualified yet" from "qualification failed, retry" (see
   *  Research_Agent's qualification_attempts table / migrations/004). */
  qualification_attempt: {
    status: "succeeded" | "failed";
    error_reason: string | null;
    error_detail: string | null;
    attempt_count: number;
    last_attempted_at: string;
  } | null;
  contacts: Array<{
    email: string;
    first_name: string | null;
    last_name: string | null;
    position: string | null;
    seniority: string | null;
    confidence: number | null;
    verification: string | null;
    linkedin_url: string | null;
    /** How close the person is to the recruiting decision (0-100), whether that is enough, and why. */
    relevance?: number;
    suitable?: boolean;
    why?: string;
  }>;
  /** Where contact discovery stands for this company, worked out from the stored contacts and Hunter history. */
  contact_discovery?: ContactDiscovery;
  outreach_ready?: boolean;
  has_linkedin_contact?: boolean;
  /** Why the company is or is not ready for Outreach in this run. A Tier A/B company is always ready;
   *  what the readiness checks found for it is in `advisories`, as notes, never as a block. */
  handoff?: {
    ready: boolean; reasons: HandoffReason[]; advisories?: HandoffReason[]; review_required?: boolean; advanced?: boolean;
    /** Whether the run's recorded Top-N selection is known: "recorded"; "none" (the run never recorded one);
     *  or "unreadable" (the database could not be read -- retry; this is not "none"). */
    selection?: "recorded" | "none" | "unreadable";
    selection_error?: string;
  };
  /** Present when stored contacts are withheld from the response. */
  handoff_blocked?: { reason: string; reasons?: string[]; contacts_withheld: number };
  research_assessment?: CompanyResearchAssessment | null;
  research_dossier?: ResearchDossierSummary | null;
}

/** Stored contacts shown to a person for review. Not a hand-off: seeing one
 *  here says nothing about whether it may be emailed. */
export interface ReviewContacts {
  domain: string;
  review_only: true;
  outreach_eligible: boolean;
  reasons: HandoffReason[];
  review_contacts: CompanyDetail["contacts"];
}

export interface CompanyFilter {
  tier?: string;
  state?: string;
  industry?: string;
  min_score?: number;
  keyword?: string;
}

export interface SavedCompany {
  domain: string;
  saved_from_run: string | null;
  note: string | null;
  saved_at: string;
  company: CompanyDetail["company"] | null;
  score: ScoredCompany | null;
}

export interface Contact {
  domain: string;
  email: string;
  first_name: string | null;
  last_name: string | null;
  position: string | null;
  seniority: string | null;
  department: string | null;
  linkedin_url: string | null;
  confidence: number | null;
  verification: string | null;
  source: string;
  found_at: string;
  company_name: string | null;
  industry: string | null;
}

export interface RefillCandidate {
  domain: string;
  name: string | null;
  rank: number;
  score: number | null;
  tier: string | null;
  /** `has_email`: a usable address is already stored. `needs_search`: Hunter would be searched. */
  contact: "has_email" | "needs_search";
  max_searches: number;
  note: string;
}

export interface RefillSkipped {
  domain: string;
  name: string | null;
  rank: number;
  reason: string;
}

export interface HunterBudget {
  monthly_limit: number;
  used_this_month: number | null;
  remaining: number | null;
}

export interface RefillPlan {
  eligible: boolean;
  /** Why there is nothing to propose (not eligible, or nothing empty). */
  reason: string | null;
  run_id?: string;
  top_n?: number;
  open_slots: number;
  needs_contact: string[];
  added: string[];
  pending: string[];
  candidates: RefillCandidate[];
  skipped: RefillSkipped[];
  searches_per_company?: number;
  max_searches?: number;
  hunter: HunterBudget | null;
}

export interface RefillResult {
  run_id: string;
  added: string[];
  max_searches: number;
  search_domains: string[];
  job_id: string | null;
}

export interface Analytics {
  run_id: string;
  total: number;
  avg_score: number;
  tiers: Array<{ tier: string; count: number }>;
  industries: Array<{ industry: string; count: number; avg_score: number }>;
  providers: Array<{ provider: string; count: number }>;
  dimensions: Array<{ dimension: string; avg: number }>;
  score_distribution: Array<{ bucket: string; count: number }>;
  scatter: Array<{
    domain: string;
    reqs: number;
    score: number;
    tier: string;
    median_age: number | null;
    /** 'confirmed' | 'none' | 'unknown' -- see ScoredCompany.hiring_signal.
     *  A point at reqs=0 with 'unknown' was never confirmed as having zero
     *  openings; no source gave a confirmed answer for that company. 'none'
     *  means a source of the company's own was read and lists no open roles. */
    hiring_signal?: "confirmed" | "none" | "unknown" | null;
    /** Why a point at zero open roles has no confirmed role (see ScoredCompany.job_source_reason). */
    jobs_reason?: { code: JobSourceReasonCode; label: string } | null;
  }>;
}

export interface SuppressedCompany {
  domain: string;
  reason: string | null;
  added_at: string;
  company_name: string | null;
}

export interface ApiKeyStatus {
  name: string;
  configured: boolean;
  masked: string | null;
}

export interface IcpBasics {
  active_region: string;
  available_regions: Array<{ key: string; label: string }>;
  // Editable from the Settings page's Built-in ICP card:
  sweet_min: number;
  sweet_max: number;
  revenue_sweet_min: number | null;
  // Displayed on the same card, read-only:
  hard_min: number;
  hard_max: number;
  funding_preferred: boolean;
  tier_a_threshold: number;
  tier_b_threshold: number;
  tier_c_threshold: number;
  target_industries: string[];
  practice_areas: string[];
  require_us_presence: boolean;
  min_relevant_reqs: number | null;
  competitor_recruiter_req_share: number | null;
}

export interface IcpBasicsUpdate {
  sweet_min?: number;
  sweet_max?: number;
  revenue_sweet_min?: number;
}

export interface Settings {
  profile: string | null;
  weights: Record<string, number>;
  tiers: Record<string, number>;
  icp_basics: IcpBasics;
  api_keys: ApiKeyStatus[];
}

export interface UsageDailyBucket {
  date: string;
  requests: number;
  failures: number;
  total_tokens: number;
  /** Estimated cost for the day (see AiUsageSummary.cost_is_estimate). */
  est_cost_usd?: number;
  grounding_requests?: number;
}

export interface ProviderUsage {
  requests: number;
  successes: number;
  failures: number;
  retries: number;
  rate_limited_429: number;
  quota_exhausted: number;
  connection_errors: number;
  parse_errors: number;
  other_errors: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  avg_latency_ms: number | null;
  daily: UsageDailyBucket[];
  /** AI usage monitoring (present once migration 020 / 019 is applied). */
  thinking_tokens?: number;
  cached_tokens?: number;
  tool_tokens?: number;
  grounding_requests?: number;
  est_cost_usd?: number;
  retry_attempts?: number;
}

/** One row of the grouped AI-usage breakdown (by agent/stage/model/etc). */
export interface UsageBreakdownRow {
  group: string;
  requests: number;
  failures: number;
  retry_attempts: number;
  prompt_tokens: number;
  completion_tokens: number;
  thinking_tokens: number;
  cached_tokens: number;
  tool_tokens: number;
  total_tokens: number;
  grounding_requests: number;
  /** Token cost only; Exa and Serper have their own below. */
  est_cost_usd: number;
  exa_searches?: number;
  exa_cost_usd?: number;
  serper_searches?: number;
  serper_cost_usd?: number;
}

/** What the usage panel counts. Google's searches run inside Gemini requests, so its `requests` are the
 *  Gemini requests that searched and are not in the total's. */
export type UsageServiceKey = "gemini" | "google_search" | "exa" | "serper";
export interface UsageService {
  requests: number;
  failures: number;
  retry_attempts: number;
  searches: number;
  prompt_tokens: number;
  completion_tokens: number;
  thinking_tokens: number;
  cached_tokens: number;
  tool_tokens: number;
  total_tokens: number;
  cost_usd: number;
}
export type UsageServices = Record<UsageServiceKey | "total", UsageService>;

export type UsageGroupBy =
  | "agent" | "stage" | "model" | "company" | "run" | "campaign" | "provider" | "day";

/** One individual request in the paginated usage log (no prompt/response body). */
export interface UsageLogRow {
  id: number;
  created_at: string;
  agent: string | null;
  provider: string;
  stage: string | null;
  call_kind: string;
  model: string | null;
  response_model: string | null;
  domain: string | null;
  run_id: string | null;
  campaign_id: string | null;
  request_id: string | null;
  attempt_no: number | null;
  success: boolean;
  status_code: number | null;
  error_kind: string | null;
  retry_count: number | null;
  latency_ms: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  thinking_tokens: number | null;
  cached_tokens: number | null;
  tool_tokens: number | null;
  total_tokens: number | null;
  grounding_requests: number | null;
  est_cost_usd: number | null;
  pricing_version: string | null;
}

export interface UsageLogPage {
  rows: UsageLogRow[];
  next_before_id: number | null;
  has_more: boolean;
  cost_is_estimate: boolean;
}

/** What one server process asked of its database since it started (GET
 *  /db-usage, the same shape from both agents). In memory on the server:
 *  reading it makes no database request. */
export interface DatabaseUsage {
  since_seconds: number;
  requests: number;
  bytes: number;
  /** Costliest first. */
  tables: Array<{ table: string; requests: number; bytes: number }>;
  /** null until the process has been up for an hour. */
  projected_month: { egress_bytes: number; log_bytes: number } | null;
  limits: { egress_bytes: number; log_bytes: number };
  level: "ok" | "warn" | "alert" | "unknown";
}

/** Google Search grounding estimate. Grounding is billed per query with a free
 *  allowance granted PER CALENDAR MONTH (5,000 for Gemini 3, shared across
 *  models), so its dollar cost is computed month-by-month: the allowance applies
 *  once per month, so a two-month window frees 2x and a sub-month window still
 *  frees one month. It is the single largest Vertex line item, surfaced on its
 *  own. Absent when pricing.yaml has no grounding block. */
export interface GroundingMonth {
  month: string;        // "YYYY-MM"
  requests: number;
  billable: number;
}
export interface GroundingUsage {
  /** What the searches would cost if the whole monthly allowance were still free; null for one run. */
  after_allowance_usd?: number | null;
  requests: number;
  free_requests_per_month: number;   // per-month allowance
  per_thousand_after: number;
  months_covered: number;
  free_allowance_total: number;      // allowance x months covered
  billable_requests: number;
  est_cost_usd: number | null;
  by_month: GroundingMonth[];
  full_month_window: boolean;
}

/** Requests recorded before cost monitoring: priced from their token totals, searches unknown. */
export interface UsageHistory {
  estimated_requests: number;
  estimated_usd: number;
  unpriced_requests: number;
  until: string | null;
}

/** Spend and what it bought, per agent (usage_insights.units). Cost includes searches at list price. */
export interface UsageUnits {
  /** Spend of fully recorded requests only; averages divide this. */
  measured_usd?: number;
  measured_drafting_usd?: number;
  partly_recorded_companies?: number;
  total_usd: number;
  drafting_usd: number;
  researched_companies: number;
  qualified_prospects: number;
  drafts: number;
  /** Runs that researched a company, and what they cost with all their stages. */
  research_runs?: number;
  run_usd?: number;
}

export interface UsageAlert { kind: string; message: string }

export interface UsageFilterOptions {
  stages: string[];
  models: string[];
  companies: string[];
  runs: string[];
  providers?: UsageServiceKey[];
}

export interface UsageSummary {
  units?: UsageUnits;
  alerts?: UsageAlert[];
  filter_options?: UsageFilterOptions;
  /** Set only when the window was requested as an hours-back count (e.g.
   *  "Last 7 Days"); null for "All Time" and for an explicit `since`
   *  (e.g. "Latest Research Run"). */
  window_hours: number | null;
  /** Echoes back whatever cutoff the backend actually used, if any -- null
   *  means "All Time" (no lower bound). */
  since: string | null;
  providers: {
    gemini: ProviderUsage;
    hunter: ProviderUsage;
    /** Research only. */
    exa?: ProviderUsage;
    serper?: ProviderUsage;
  };
  services?: UsageServices;
  /** AI usage monitoring additions (present once the usage columns exist). */
  until?: string | null;
  cost_is_estimate?: boolean;
  pricing_version?: string | null;
  dropped_records?: number;
  grounding?: GroundingUsage | null;
  history?: UsageHistory;
  group_by?: UsageGroupBy | null;
  breakdown?: UsageBreakdownRow[] | null;
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status} ${res.statusText}: ${body}`);
  }
  return res.json();
}

/** The Outreach half of a company delete plan (see Outreach's ProspectDeletePlan). */
export type OutreachDeleteImpact =
  | ({ status: "ok" } & ProspectDeletePlan)
  | { status: "not_configured" }
  | { status: "unreachable"; error?: string };

export interface CompanyDeletePlan {
  domain: string;
  name: string | null;
  /** Why a delete would be refused right now (suppression list, unfinished job), or null. */
  refusal: string | null;
  research: { scores: number; qualifications: number; job_postings: number; contacts: number;
              saved_companies: number; runs: number };
  outreach: OutreachDeleteImpact;
}

export interface CompanyDeleteResult {
  status: string;
  domain: string;
  also_claimed_by: string[];
  outreach:
    | { status: "not_configured" }
    | ({ status: "ok" } & Partial<ProspectDeleteResult>);
}

/** The viewer's offset in minutes east of UTC: the usage panel's days are local days. */
const tzOffset = () => String(-new Date().getTimezoneOffset());

export const researchApi = {
  baseUrl: BASE,

  regions: () => req<RegionOptions>("/regions"),

  startDiscover: (body: DiscoverRequest = {}) =>
    req<{ job_id: string; region: string }>("/discover", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listRuns: () => req<RunSummary[]>("/runs"),

  /** Every saved run (listRuns stops at the newest 50), for the usage run filter. */
  getUsageRuns: () => req<Pick<RunSummary, "run_id" | "label" | "started_at">[]>("/settings/usage/runs"),

  renameRun: (runId: string, label: string) =>
    req<{ status: string }>(`/runs/${runId}`, {
      method: "PATCH",
      body: JSON.stringify({ label }),
    }),

  deleteRun: (runId: string) => req<{ status: string }>(`/runs/${runId}`, { method: "DELETE" }),

  /** What deleting a company would remove, counted: its research records and (asked of Outreach) its prospect,
   *  campaign items, drafts and conversation. Reads only. */
  companyDeletePlan: (domain: string) =>
    req<CompanyDeletePlan>(`/companies/${encodeURIComponent(domain)}/delete-plan`),

  /** Permanently removes a company from the active system: its research records (every run) AND its Outreach
   *  prospect, campaign items and drafts. Items already sent or answered need `confirmEngaged`.
   *  `also_claimed_by` names other stored companies that list this domain as their own address. */
  deleteCompany: (domain: string, opts: { confirmEngaged?: boolean } = {}) =>
    req<CompanyDeleteResult>(
      `/companies/${encodeURIComponent(domain)}${opts.confirmEngaged ? "?confirm_engaged=true" : ""}`,
      { method: "DELETE" },
    ),

  resumeRun: (runId: string) =>
    req<{ job_id: string; run_id: string; stalled_count: number }>(`/runs/${runId}/resume`, { method: "POST" }),

  /** Research a limited-research company in full: one paid job. The key makes a repeat the same job. */
  researchFully: (runId: string, domain: string, idempotencyKey: string) =>
    req<{ job_id: string; run_id: string }>(
      `/runs/${runId}/companies/${encodeURIComponent(domain)}/research-full`,
      { method: "POST", headers: { "Idempotency-Key": idempotencyKey } },
    ),

  runCompanies: (runId: string, filter: CompanyFilter = {}) => {
    const params = new URLSearchParams();
    if (filter.tier) params.set("tier", filter.tier);
    if (filter.state) params.set("state", filter.state);
    if (filter.industry) params.set("industry", filter.industry);
    if (filter.min_score !== undefined) params.set("min_score", String(filter.min_score));
    if (filter.keyword) params.set("keyword", filter.keyword);
    const qs = params.toString();
    return req<ScoredCompany[]>(`/runs/${runId}/companies${qs ? `?${qs}` : ""}`);
  },

  companyDetail: (runId: string, domain: string) =>
    req<CompanyDetail>(`/runs/${runId}/companies/${domain}`),

  reviewContacts: (runId: string, domain: string) =>
    req<ReviewContacts>(`/runs/${runId}/companies/${domain}/review-contacts`),

  companyDossier: (runId: string, domain: string) =>
    req<ResearchDossier>(`/runs/${runId}/companies/${domain}/dossier`),

  suppress: (runId: string, domain: string, reason: string) =>
    req<{ status: string }>(`/runs/${runId}/suppression`, {
      method: "POST",
      body: JSON.stringify({ domain, reason }),
    }),

  /** Whether there is anything to continue (read-only, no company record read). */
  advanceOverview: (runId: string) =>
    req<AdvanceOverview>(`/runs/${encodeURIComponent(runId)}/advance?summary=true`),

  /** What continuing a run would select (read-only). Without tiers, the run's own choice is used. */
  advancePlan: (runId: string, tiers?: AdvanceTiers, limit?: number) => {
    const p = new URLSearchParams();
    if (tiers) p.set("tiers", tiers);
    if (limit) p.set("limit", String(limit));
    return req<AdvancePlan>(`/runs/${encodeURIComponent(runId)}/advance${p.size ? `?${p}` : ""}`);
  },

  /** Qualify, find contacts and create the campaign for a finished run, without repeating research. */
  startAdvance: (runId: string, tiers?: AdvanceTiers, limit?: number) =>
    req<{ job_id: string; companies: number }>(`/runs/${encodeURIComponent(runId)}/advance`, {
      method: "POST",
      body: JSON.stringify({ tiers: tiers ?? null, limit: limit ?? null }),
    }),

  startQualify: (runId: string, tiers: string[] | null, force = false, domains?: string[]) =>
    req<{ job_id: string | null; message?: string; provider?: string; companies?: number }>(
      `/runs/${runId}/qualify`,
      { method: "POST", body: JSON.stringify({ tiers, force, domains: domains ?? null }) },
    ),

  listFailedQualifications: (runId: string) =>
    req<ScoredCompany[]>(`/runs/${runId}/qualify/failed`),

  retryFailedQualifications: (runId: string) =>
    req<{ job_id: string | null; message?: string; provider?: string; companies?: number }>(
      `/runs/${runId}/qualify/retry-failed`,
      { method: "POST" },
    ),

  /** What a manual Top N refill would add (read-only: nothing is searched or recorded). */
  refillPlan: (runId: string) => req<RefillPlan>(`/runs/${encodeURIComponent(runId)}/advancement/refill`),

  /** Adds the chosen replacements to the run's Top N and starts the contact search for those that need one.
   *  The server refuses unless `approvedSearches` covers the most Hunter searches they could spend. */
  applyRefill: (runId: string, domains: string[], approvedSearches: number) =>
    req<RefillResult>(`/runs/${encodeURIComponent(runId)}/advancement/refill`, {
      method: "POST",
      body: JSON.stringify({ domains, approved_searches: approvedSearches }),
    }),

  startContacts: (runId: string, tiers: string[] | null, force = false, domains?: string[]) =>
    req<{ job_id: string | null; message?: string; companies?: number }>(`/runs/${runId}/contacts`, {
      method: "POST",
      body: JSON.stringify({ tiers, force, domains: domains ?? null }),
    }),

  analytics: (runId: string | "all") => req<Analytics>(`/runs/${runId}/analytics`),

  listContacts: (runId: string | "all" = "all") => req<Contact[]>(`/runs/${runId}/contacts`),

  listSaved: (runId: string | "all" = "all") => req<SavedCompany[]>(`/runs/${runId}/saved`),

  savedDomains: (runId: string | "all" = "all") => req<string[]>(`/runs/${runId}/saved/domains`),

  save: (domain: string, runId: string | null, note?: string) =>
    req<{ status: string }>(`/runs/${runId || "all"}/saved`, {
      method: "POST",
      body: JSON.stringify({ domain, note: note ?? null }),
    }),

  unsave: (domain: string, runId: string | null = null) =>
    req<{ status: string }>(`/runs/${runId || "all"}/saved/${encodeURIComponent(domain)}`, { method: "DELETE" }),

  listSuppression: (runId: string | "all" = "all") => req<SuppressedCompany[]>(`/runs/${runId}/suppression`),

  addSuppression: (domain: string, reason: string, runId: string | "all" = "all") =>
    req<{ status: string }>(`/runs/${runId}/suppression`, {
      method: "POST",
      body: JSON.stringify({ domain, reason }),
    }),

  removeSuppression: (domain: string, runId: string | "all" = "all") =>
    req<{ status: string }>(`/runs/${runId}/suppression/${encodeURIComponent(domain)}`, { method: "DELETE" }),

  getSettings: () => req<Settings>("/settings"),

  /** Pass exactly one of `hours` (e.g. 24*7 for "Last 7 Days") or `since`
   *  (an ISO timestamp, e.g. a run's started_at, for "Latest Research
   *  Run") -- omit both for "All Time". */
  getUsage: (
    opts: { hours?: number; since?: string; until?: string; groupBy?: UsageGroupBy; runId?: string } = {},
  ) => {
    const params = new URLSearchParams();
    if (opts.since) params.set("since", opts.since);
    else if (opts.hours !== undefined) params.set("hours", String(opts.hours));
    if (opts.until) params.set("until", opts.until);
    if (opts.groupBy) params.set("group_by", opts.groupBy);
    if (opts.runId) params.set("run_id", opts.runId);
    params.set("tz_offset", tzOffset());
    const qs = params.toString();
    return req<UsageSummary>(`/settings/usage${qs ? `?${qs}` : ""}`);
  },

  /** One keyset page of the AI-usage request log. Pass the previous page's
   *  `next_before_id` as `beforeId` for the next page. No prompt/response text. */
  getUsageLog: (
    opts: {
      hours?: number; since?: string; until?: string; beforeId?: number; limit?: number;
      provider?: string; agent?: string; stage?: string; model?: string;
      domain?: string; runId?: string; campaignId?: string; success?: boolean;
    } = {},
  ) => {
    const p = new URLSearchParams();
    if (opts.since) p.set("since", opts.since);
    if (opts.until) p.set("until", opts.until);
    if (opts.beforeId !== undefined) p.set("before_id", String(opts.beforeId));
    if (opts.limit !== undefined) p.set("limit", String(opts.limit));
    for (const [k, v] of Object.entries({
      provider: opts.provider, agent: opts.agent, stage: opts.stage, model: opts.model,
      domain: opts.domain, run_id: opts.runId, campaign_id: opts.campaignId,
    })) if (v) p.set(k, v);
    if (opts.success !== undefined) p.set("success", String(opts.success));
    const qs = p.toString();
    return req<UsageLogPage>(`/settings/usage/log${qs ? `?${qs}` : ""}`);
  },

  /** Download link for a usage export (CSV/Excel), honouring the panel's
   *  filters. A plain `<a href>` so the browser's file-download flow handles it. */
  usageExportUrl: (opts: {
    format: "csv" | "xlsx"; kind?: "log" | "summary"; hours?: number; since?: string;
    until?: string; groupBy?: UsageGroupBy; provider?: string; agent?: string;
    stage?: string; model?: string; domain?: string; runId?: string; campaignId?: string; success?: boolean;
  }) => {
    const p = new URLSearchParams({ format: opts.format, kind: opts.kind ?? "log" });
    if (opts.since) p.set("since", opts.since);
    else if (opts.hours !== undefined) p.set("hours", String(opts.hours));
    if (opts.until) p.set("until", opts.until);
    if (opts.groupBy) p.set("group_by", opts.groupBy);
    p.set("tz_offset", tzOffset());
    for (const [k, v] of Object.entries({
      provider: opts.provider, agent: opts.agent, stage: opts.stage, model: opts.model,
      domain: opts.domain, run_id: opts.runId, campaign_id: opts.campaignId,
    })) if (v) p.set(k, v);
    if (opts.success !== undefined) p.set("success", String(opts.success));
    return withToken(`${BASE}/settings/usage/export?${p.toString()}`);
  },

  databaseUsage: () => req<DatabaseUsage>("/db-usage"),

  updateIcpBasics: (fields: IcpBasicsUpdate) =>
    req<{ status: string; icp_basics: IcpBasics }>("/settings/icp", {
      method: "PATCH",
      body: JSON.stringify(fields),
    }),

  /** URLs for the two on-demand, read-only exports (see Research_Agent's
   *  GET /runs/{run_id}/export/excel|pdf) -- plain download links, not
   *  fetch() calls, so the browser's native file-download flow handles the
   *  streamed response (same pattern as any `<a href>` file download). */
  exportExcelUrl: (runId: string) => withToken(`${BASE}/runs/${runId}/export/excel`),
  exportPdfUrl: (runId: string) => withToken(`${BASE}/runs/${runId}/export/pdf`),

  jobStatus: (jobId: string) => req<JobSnapshot>(`/jobs/${jobId}`),

  cancelJob: (jobId: string) =>
    req<JobSnapshot>(`/jobs/${jobId}/cancel`, { method: "POST" }),

  resumeJob: (jobId: string) =>
    req<JobSnapshot>(`/jobs/${jobId}/resume`, { method: "POST" }),

  jobSocket: (jobId: string, onMessage: (s: JobSnapshot) => void): WebSocket => {
    const wsBase = BASE.replace(/^http/, "ws");
    const ws = new WebSocket(withToken(`${wsBase}/jobs/${jobId}/ws`));
    ws.onmessage = (ev) => onMessage(JSON.parse(ev.data));
    return ws;
  },
};

export type AdvanceTiers = "A" | "AB" | "ABC";

export interface AdvanceOverview {
  run_id: string;
  original_tiers: AdvanceTiers | null;
  recorded: boolean;
  /** Companies in the recorded selection; 0 while none is recorded. */
  selected: number;
  /** Companies of each tier a selection can take: those in `outside_region` are not counted. */
  available: { A: number; B: number; C: number };
  outside_region?: OutsideRegion[];
}

/** A scored company of an eligible tier that the run leaves out because of where it is headquartered. */
export interface OutsideRegion {
  domain: string;
  tier: string;
  reason: string;
}

/** What continuing a finished run would do (GET /runs/{id}/advance). */
export interface AdvancePlan {
  run_id: string;
  original_tiers: AdvanceTiers | null;
  recorded: boolean;
  tiers: AdvanceTiers | null;
  limit: number | null;
  available: { A: number; B: number; C: number };
  unresearched: number;
  needs_tiers: boolean;
  companies: Array<{ domain: string; name: string | null; tier: string | null; score: number | null; qualified: boolean; has_contact: boolean }>;
  to_qualify: number;
  max_hunter_searches: number;
  hunter: { monthly_limit: number; used_this_month: number | null; remaining: number | null } | null;
}
