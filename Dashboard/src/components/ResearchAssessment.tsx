import type {
  CompanyEvidence,
  CompanyResearchEvidence,
  CompanyResearchAssessment,
  CompanyResearchAssessmentSummary,
} from "../agents/research";
import type { CompanyDetail } from "../agents/research";
import {
  ASSESSMENT_CATEGORIES,
  ASSESSMENT_HIRING_MODELS,
  formatAssessmentValue,
} from "./assessmentFilterLogic";
import { presentedEnrichmentStatus } from "../discoverResult";
import { describeGap } from "../pages/research/fieldGaps";

/** A readable name for an evidence source. A machine label such as
 *  "gemini_grounded_search" says nothing to a reader, so the page's host is shown instead. */
function sourceLabel(evidence: CompanyEvidence): string {
  const name = evidence.source_name || "";
  if (/^[a-z0-9]+(_[a-z0-9]+)+$/.test(name)) {
    try {
      return new URL(evidence.source_url ?? "").hostname.replace(/^www\./, "");
    } catch {
      return formatAssessmentValue(name);
    }
  }
  return name || evidence.source_url || "";
}

function EvidenceReferences({ ids, evidenceById }: { ids: string[]; evidenceById: Map<string, CompanyEvidence> }) {
  if (ids.length === 0) return <p className="assessment-muted">No linked evidence recorded.</p>;
  return (
    <ul className="assessment-evidence-links">
      {ids.map((id) => {
        const evidence = evidenceById.get(id);
        return <li key={id}>{evidence ? <>
          {evidence.source_url ? <a href={evidence.source_url} target="_blank" rel="noreferrer" title={evidence.source_url}>{sourceLabel(evidence)}</a> : evidence.source_name || "Source unavailable"}
          {` · ${formatAssessmentValue(evidence.evidence_status)} · ${formatAssessmentValue(evidence.confidence)} confidence · ${evidenceDate(evidence.retrieved_at)}`}
        </> : `Evidence ${id} is not available in this assessment.`}</li>;
      })}
    </ul>
  );
}

function evidenceDate(value: string | null): string {
  if (!value) return "Not recorded";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function evidenceGroups(evidence: CompanyEvidence[]): CompanyEvidence[][] {
  const groups = new Map<string, CompanyEvidence[]>();
  for (const row of evidence) {
    const key = [row.criterion, row.source_name || "Source unavailable", row.source_type || ""].join("\u001f");
    groups.set(key, [...(groups.get(key) || []), row]);
  }
  return [...groups.values()];
}

const CRITERIA: Array<[string, string]> = [
  ["website", "Official company website identified"],
  ["us_hq", "US headquarters supported by evidence"],
  ["company_size", "Company size supported by evidence"],
  ["role_links", "At least three current role links recorded"],
  ["csg_relevant_opening", "Relevant current opening recorded"],
  ["hiring_model", "Hiring-model assessment supported or explicitly unavailable"],
  ["service_fit", "Service fit supported by evidence"],
];

const RESEARCH_FIELDS: Array<[string, string]> = [
  ["official_website", "Official website"],
  ["headquarters", "Headquarters"],
  ["employee_range", "Employee range"],
  ["company_classification", "Company classification"],
  ["business_category", "Business category"],
  ["leadership", "Leadership"],
  ["services", "Services"],
  ["hiring_service_fit", "Hiring and service fit"],
  ["revenue", "Revenue"],
  ["funding", "Funding"],
  ["industry", "Industry"],
  ["description", "Company description"],
];

type ResearchOutcomes = NonNullable<CompanyDetail["company"]["research_outcomes"]>;

const FIELD_STATUS_LABEL: Record<string, string> = {
  accepted_and_mapped: "Verified and recorded",
  carried_forward: "Previously stored (not re-verified in this run)",
  discovery_hint_unverified: "Discovery hint — unverified",
  searched_but_not_found: "Not found — searched, no supported value",
  not_searched: "Not researched",
  not_returned: "Provider failure — no answer received",
  found_but_rejected: "Needs review",
};

type FieldOutcome = ResearchOutcomes[string];

/** One label that says how this field's value was established, or why it has none. */
function fieldStatusLabel(outcome: FieldOutcome | undefined): string {
  if (!outcome?.status) return "Not recorded";
  if (outcome.status === "accepted_and_mapped") {
    if (outcome.verification === "page_verified") return "Verified on the source page";
    if (outcome.verification === "official_site_fetch") return "Verified on the company's own site";
    // Kept on the model's word with a source URL; never presented as verified.
    if (outcome.verification === "model_reported") return "Reported by the model — not verified";
  }
  if (outcome.status === "found_but_rejected") return describeGap(outcome).label;
  return FIELD_STATUS_LABEL[outcome.status] || formatAssessmentValue(outcome.status);
}

const ENRICHMENT_STATUS_LABEL: Record<string, string> = {
  complete: "Completed",
  complete_with_gaps: "Completed with unavailable fields",
  partial: "Partially researched",
  needs_review: "Needs review",
  research_incomplete: "Research incomplete",
  failed: "Did not finish",
};

const OPERATIONAL_REASON_LABEL: Record<string, string> = {
  no_api_key: "no research provider key is configured",
  quota_exhausted: "a provider quota limit was reached",
  rate_limited: "the provider rate limit was reached",
  connection_error: "the provider could not be reached",
  timeout: "request timed out",
  parse_error: "the provider response could not be parsed",
  request_error: "the provider request failed",
  interrupted: "research was interrupted",
};

type SiteProfile = NonNullable<ResearchOutcomes["_site_profile"]>;

const STAGE_LABEL: Record<string, string> = {
  identity: "Identity",
  financials: "Financials",
  profile: "Profile",
  market: "Market",
  gap_fill: "Gap fill",
};

function providerFailures(outcomes?: ResearchOutcomes): number {
  return Object.entries(outcomes ?? {}).filter(
    ([field, outcome]) => !field.startsWith("_") && outcome?.status === "not_returned",
  ).length;
}

/** One row per firmographic stage, from the per-stage metrics when present and
 *  from the summary's stage list for records written before those existed. */
function researchStageRows(outcomes?: ResearchOutcomes) {
  const metrics = outcomes?._metrics?.stage_metrics || [];
  const failures = outcomes?._summary?.stage_failures || {};
  if (metrics.length > 0) {
    return metrics.map((item) => ({
      stage: String(item.stage || ""),
      reason: item.reason ? String(item.reason) : failures[String(item.stage)] || null,
      calls: typeof item.calls === "number" ? item.calls : undefined,
      reused: Boolean(item.reused),
    }));
  }
  const resumed = outcomes?._summary?.resumed_stages || [];
  return (outcomes?._summary?.research_stages || []).map((stage) => ({
    stage,
    reason: failures[stage] || null,
    calls: undefined,
    reused: resumed.includes(stage),
  }));
}

const SITE_STATUS_LABEL: Record<string, string> = {
  ok: "Official site read",
  error: "Official site could not be read",
  timeout: "Official site read timed out",
  skipped: "Official site was not checked",
};

const SITE_FIELD_LABEL: Record<string, string> = {
  accepted: "Accepted from official site",
  already_verified: "Already verified by stronger research",
  missing_on_site: "Not present on official site",
};

export function OfficialSiteProfile({
  profile,
  researchEvidence,
}: {
  profile?: SiteProfile;
  researchEvidence?: CompanyResearchEvidence[];
}) {
  if (!profile) return null;
  const informational = (researchEvidence || []).filter((item) => item.informational);
  const fields = Object.entries(profile.fields || {});
  return (
    <div className="assessment-block">
      <h4>Official site research</h4>
      <p className="assessment-muted">
        {SITE_STATUS_LABEL[String(profile.status)] || formatAssessmentValue(String(profile.status))}
        {profile.extractor ? ` · extractor ${profile.extractor}` : ""}
        {profile.job_link_count ? ` · ${profile.job_link_count} job link${profile.job_link_count === 1 ? "" : "s"} observed` : ""}
      </p>
      {profile.error && <p className="error-text">Operational detail: {profile.error}</p>}
      {profile.careers_url && <p className="assessment-muted">Careers page: <a href={profile.careers_url} target="_blank" rel="noreferrer">{profile.careers_url}</a></p>}
      {fields.length > 0 && <ul className="assessment-evidence-links">
        {fields.map(([field, state]) => <li key={field}>
          <strong>{field.replaceAll("_", " ")}</strong> · {SITE_FIELD_LABEL[state] || formatAssessmentValue(state)}
        </li>)}
      </ul>}
      {profile.technologies && profile.technologies.length > 0 && <p className="assessment-muted">
        Technologies observed: {profile.technologies.join(", ")}
      </p>}
      {profile.pages && profile.pages.length > 0 && <details>
        <summary>Official-site pages checked ({profile.pages.length})</summary>
        <ul className="assessment-evidence-links">
          {profile.pages.map((page, index) => <li key={`${page.url}-${index}`}>
            <a href={page.url} target="_blank" rel="noreferrer">{page.url}</a>
            {` · ${String(page.status)}${page.kind ? ` · ${page.kind}` : ""}`}
          </li>)}
        </ul>
      </details>}
      {informational.length > 0 && <details>
        <summary>Official-site evidence ({informational.length})</summary>
        <ul className="assessment-evidence-links">
          {informational.map((item, index) => <li key={`${item.evidence_key || item.field}-${index}`}>
            <strong>{(item.field || "informational").replaceAll("_", " ")}</strong>
            {item.excerpt ? ` · ${item.excerpt}` : ""}
            {item.source_url ? <> · <a href={item.source_url} target="_blank" rel="noreferrer">source</a></> : null}
          </li>)}
        </ul>
      </details>}
    </div>
  );
}

export function FieldResearchOutcomes({
  outcomes,
  researchEvidence,
}: {
  outcomes?: ResearchOutcomes;
  researchEvidence?: CompanyResearchEvidence[];
}) {
  if ((!outcomes || Object.keys(outcomes).length === 0) && !researchEvidence?.length) return null;
  const detail = [
    ...RESEARCH_FIELDS.map(([field]) => outcomes?.[field]?.reason || ""),
    ...Object.values(outcomes?._summary?.missing_fields || {}),
    ...Object.values(outcomes?._summary?.review_fields || {}),
  ].join(" ");
  const overallStatus = presentedEnrichmentStatus(
    outcomes?._summary?.status,
    outcomes?._summary?.failure_reason,
    detail,
  );
  const overallReason = overallStatus === "failed" ? outcomes?._summary?.failure_reason : undefined;
  const stageRows = researchStageRows(outcomes);
  return (
    <div className="assessment-block">
      <h4>Field research outcomes</h4>
      {outcomes?._grounding && <p className="assessment-muted">
        Grounding: {outcomes._grounding.available ? "provider support segments available" : "unavailable in the last reply — values that came with a source URL were kept as model-reported (not verified)"}
        {outcomes._grounding.reason ? ` (${outcomes._grounding.reason})` : ""}
        {typeof outcomes._grounding.grounding_chunk_count === "number"
          ? ` · ${outcomes._grounding.grounding_chunk_count} source chunks · ${String(outcomes._grounding.grounding_support_segment_count ?? 0)} support segments`
          : ""}
      </p>}
      {overallStatus && <p className="assessment-muted">
        Firmographic research: {ENRICHMENT_STATUS_LABEL[overallStatus] || formatAssessmentValue(overallStatus)}
        {overallReason ? ` (${OPERATIONAL_REASON_LABEL[overallReason] || "enrichment did not finish"})` : ""}
      </p>}
      {outcomes?._summary?.counts && <p className="assessment-muted">
        {`Verified in this run: ${outcomes._summary.counts.verified ?? 0} · Carried forward: ${outcomes._summary.counts.carried_forward ?? 0} · ${outcomes._summary.counts.model_reported ? `Model-reported (not verified): ${outcomes._summary.counts.model_reported} · ` : ""}Discovery hints (unverified): ${outcomes._summary.counts.discovery_hints ?? 0} · Searched, nothing found: ${outcomes._summary.counts.searched_but_not_found ?? 0} · Found, not accepted: ${outcomes._summary.counts.found_but_rejected ?? 0}${providerFailures(outcomes) ? ` · Provider failures: ${providerFailures(outcomes)}` : ""}`}
      </p>}
      {stageRows.length > 0 && (
        <div className="assessment-block">
          <h4>Research progress</h4>
          <ul className="assessment-evidence-links">
            {stageRows.map((row, index) => (
              <li key={`${row.stage}-${index}`}>
                <strong>{STAGE_LABEL[row.stage] || formatAssessmentValue(row.stage)}</strong>
                {row.reason
                  ? ` · did not complete (${OPERATIONAL_REASON_LABEL[row.reason] || formatAssessmentValue(row.reason)})`
                  : " · completed"}
                {row.reused ? " · reused from the earlier attempt" : ""}
                {row.calls !== undefined ? ` · ${row.calls} provider call${row.calls === 1 ? "" : "s"}` : ""}
              </li>
            ))}
          </ul>
        </div>
      )}
      <ul className="assessment-criteria">
        {RESEARCH_FIELDS.map(([field, label]) => {
          const outcome = outcomes?.[field];
          const evidence = researchEvidence?.filter((item) => item.field === field) || [];
          if (!outcome && evidence.length === 0) return null;
          return <li key={field}>
            <span>{label}</span>
            <strong>{fieldStatusLabel(outcome)}</strong>
            {describeGap(outcome).text && (
              <small className="chip-candidate" data-testid="outcome-candidate">
                Found: {describeGap(outcome).text}. Not used in scoring or hand-off.
                {outcome?.candidate?.source_url
                  ? <> · <a href={outcome.candidate.source_url} target="_blank" rel="noreferrer">Cited source</a></>
                  : null}
              </small>
            )}
            {outcome?.reason && <small>{outcome.reason}</small>}
            {evidence.map((item, index) => {
              const claim = item.claim
                ? Object.entries(item.claim).map(([key, value]) => `${key.replaceAll("_", " ")}: ${String(value)}`).join("; ")
                : "";
              return <small key={`${field}-${index}`}>
                {claim && <>{claim}{item.excerpt ? " · " : ""}</>}
                {item.excerpt || "Evidence excerpt not recorded."}
                {item.source_url
                  ? <> · <a href={item.source_url} target="_blank" rel="noreferrer">Source</a></>
                  : " · Source URL unavailable"}
              </small>;
            })}
          </li>;
        })}
      </ul>
      <OfficialSiteProfile profile={outcomes?._site_profile} researchEvidence={researchEvidence} />
    </div>
  );
}

export function ResearchAssessmentPanel({
  assessment,
  outcomes,
  researchEvidence,
}: {
  assessment: CompanyResearchAssessment | null | undefined;
  outcomes?: ResearchOutcomes;
  researchEvidence?: CompanyResearchEvidence[];
}) {
  if (!assessment) {
    return (
      <section className="card research-assessment" aria-label="Company research assessment">
        <h3 className="card-title">Company targeting & research assessment</h3>
        <p className="assessment-muted">No research assessment is available. This may be a legacy company record or an assessment has not been recorded.</p>
        <FieldResearchOutcomes outcomes={outcomes} researchEvidence={researchEvidence} />
      </section>
    );
  }

  const evidenceById = new Map(assessment.evidence.map((row) => [row.evidence_id, row]));
  const categoryRows = new Map(assessment.category_assessments.map((row) => [row.category, row]));
  const modelRows = new Map(assessment.hiring_model_assessments.map((row) => [row.model, row]));
  const criteriaRows = new Map(assessment.criteria_assessments.map((row) => [row.criterion, row]));

  return (
    <section className="card research-assessment" aria-label="Company research assessment">
      <div className="research-assessment-heading">
        <div>
          <h3 className="card-title">Company targeting & research assessment</h3>
          <p className="card-sub">Company-level evidence; individual posting delivery fit is shown separately under Open requisitions.</p>
        </div>
        <span className="assessment-version">Assessment version {assessment.assessment_version} · {evidenceDate(assessment.assessed_at)}</span>
      </div>

      <div className="assessment-block">
        <h4>Company categories</h4>
        <div className="assessment-grid">
          {ASSESSMENT_CATEGORIES.map(([category, label]) => {
            const row = categoryRows.get(category);
            return (
              <article className="assessment-item" key={category}>
                <div className="assessment-item-head"><strong>{label}</strong><span className={`assessment-state state-${row?.membership || "not_assessed"}`}>{row ? formatAssessmentValue(row.membership) : "Not assessed"}</span></div>
                <p>Evidence: {row ? formatAssessmentValue(row.evidence_status) : "Not available"}</p>
                {row && <EvidenceReferences ids={row.evidence_ids} evidenceById={evidenceById} />}
              </article>
            );
          })}
        </div>
      </div>

      <div className="assessment-block">
        <h4>Hiring models</h4>
        <p className="assessment-muted">Regional hiring evidence describes where a company has roles. It does not establish openness to external staffing. Offshore refers to Pakistan; India-only evidence does not establish Pakistan hiring.</p>
        <div className="assessment-grid">
          {ASSESSMENT_HIRING_MODELS.map(([model, label]) => {
            const row = modelRows.get(model);
            return (
              <article className="assessment-item" key={model}>
                <div className="assessment-item-head"><strong>{label}</strong><span className={`assessment-state state-${row?.regional_hiring || "not_assessed"}`}>{row ? `Regional hiring: ${formatAssessmentValue(row.regional_hiring)}` : "Not assessed"}</span></div>
                <p>Regional evidence: {row ? formatAssessmentValue(row.regional_hiring_evidence_status) : "Not available"}</p>
                {row && <EvidenceReferences ids={row.regional_hiring_evidence_ids} evidenceById={evidenceById} />}
                <p>External staffing openness: {row ? formatAssessmentValue(row.openness) : "Not assessed"} · Evidence: {row ? formatAssessmentValue(row.evidence_status) : "Not available"} · Confidence: {row?.confidence ? formatAssessmentValue(row.confidence) : "Not reported"}</p>
                {row && <EvidenceReferences ids={row.evidence_ids} evidenceById={evidenceById} />}
              </article>
            );
          })}
        </div>
      </div>

      <div className="assessment-block assessment-readiness">
        <div className="assessment-item-head">
          <h4>Research readiness</h4>
          <span className={`assessment-state state-${assessment.readiness_status}`}>{formatAssessmentValue(assessment.readiness_status)}</span>
        </div>
        {assessment.readiness_status === "rejected" && <p>Rejection reason: {assessment.rejection_reason || "No rejection reason recorded."}</p>}
        <p className="assessment-muted">Readiness is the status recorded by Research; the Dashboard does not recalculate it.</p>
        <h5>Completion criteria</h5>
        <ul className="assessment-criteria">
          {CRITERIA.map(([criterion, description]) => {
            const row = criteriaRows.get(criterion);
            return <li key={criterion}><span className={row?.result === "met" ? "criterion-met" : undefined}>{description}</span><strong>{row ? formatAssessmentValue(row.result) : "Not assessed"}</strong>{row?.notes && <small>{row.notes}</small>}</li>;
          })}
        </ul>
      </div>

      <FieldResearchOutcomes outcomes={outcomes} researchEvidence={researchEvidence} />

      <div className="assessment-block">
        <h4>Evidence records</h4>
        {assessment.evidence.length === 0 ? <p className="assessment-muted">No evidence records are available.</p> : (
          <div className="assessment-evidence-list">
            {evidenceGroups(assessment.evidence).map((group) => {
              const first = group[0];
              return <article className="assessment-evidence" key={`${first.criterion}-${first.source_url || first.source_name}`}>
                <div className="assessment-item-head"><strong>{formatAssessmentValue(first.criterion)} · {first.source_name || "Source unavailable"}</strong><span>{group.length} unique record{group.length === 1 ? "" : "s"}</span></div>
                <p>{formatAssessmentValue(first.evidence_status)} · {formatAssessmentValue(first.confidence)} confidence</p>
                {first.source_url ? <a href={first.source_url} target="_blank" rel="noreferrer">{first.source_url}</a> : <span className="assessment-muted">No source URL recorded.</span>}
                <details>
                  <summary>Show individual evidence</summary>
                  <ul className="assessment-evidence-links">
                    {group.map((row) => <li key={row.evidence_id}>
                      <strong>{row.subject || String(row.claim.title || "Job or company record")}</strong>
                      {` · ${formatAssessmentValue(row.evidence_status)} · ${formatAssessmentValue(row.confidence)} confidence · Retrieved: ${evidenceDate(row.retrieved_at)}${row.source_published_at ? ` · Published: ${evidenceDate(row.source_published_at)}` : ""}`}
                      {row.source_url ? <> · <a href={row.source_url} target="_blank" rel="noreferrer">source</a></> : null}
                      {row.excerpt ? ` · ${row.excerpt}` : ""}
                    </li>)}
                  </ul>
                </details>
              </article>;
            })}
          </div>
        )}
      </div>

      <div className="assessment-block">
        <h4>Decision makers & Hunter outcomes</h4>
        {assessment.decision_makers.length === 0 ? <p className="assessment-muted">No decision-maker records are available.</p> : (
          <div className="assessment-grid">
            {assessment.decision_makers.map((person) => (
              <article className="assessment-item" key={person.decision_maker_id}>
                <strong>{person.name}</strong><p>{person.title} · {formatAssessmentValue(person.persona)}</p>
                <p>LinkedIn: {formatAssessmentValue(person.linkedin_validation)} · Company site: {formatAssessmentValue(person.official_site_validation)}</p>
                <p>Hunter: {person.hunter_outcome ? formatAssessmentValue(person.hunter_outcome) : "Not checked"}{person.hunter_checked_at ? ` · checked ${evidenceDate(person.hunter_checked_at)}` : ""}</p>
                {person.hunter_email && <p>Hunter email: {person.hunter_email}</p>}
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

export function AssessmentSummary({ assessment }: { assessment: CompanyResearchAssessmentSummary | null | undefined }) {
  if (!assessment) return <span className="assessment-muted">No assessment</span>;
  const categories = ASSESSMENT_CATEGORIES.map(([category, label]) => {
    const row = assessment.category_assessments.find((item) => item.category === category);
    return <span key={category} className={`assessment-state state-${row?.membership || "not_assessed"}`}>{label}: {row ? formatAssessmentValue(row.membership) : "Not assessed"}</span>;
  });
  const hiringModels = ASSESSMENT_HIRING_MODELS.map(([model, label]) => {
    const row = assessment.hiring_model_assessments.find((item) => item.model === model);
    const status = row ? `Regional ${formatAssessmentValue(row.regional_hiring)} (${formatAssessmentValue(row.regional_hiring_evidence_status)}) · Staffing ${formatAssessmentValue(row.openness)} (${formatAssessmentValue(row.evidence_status)})` : "Not assessed";
    return <span key={model} className={`assessment-state state-${row?.regional_hiring || "not_assessed"}`}>{label}: {status}</span>;
  });
  return <div className="assessment-summary">{categories}{hiringModels}<span className={`assessment-state state-${assessment.readiness_status}`}>{formatAssessmentValue(assessment.readiness_status)}</span></div>;
}