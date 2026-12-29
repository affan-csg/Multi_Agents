import { researchApi, sizeText, type CompanyDetail as Detail, type ContactDiscoveryStatus, type ProvenanceValue } from "../../agents/research";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import { AtsBadge, Avatar, CompanyDetailSkeleton, EmptyState, Icon, relativeTime, type IconName } from "../../components/ui";
import { ResearchAssessmentPanel } from "../../components/ResearchAssessment";
import { ResearchDossierPanel } from "../../components/ResearchDossier";
import { HandoffStatus, withheldContactsMessage } from "../../components/HandoffStatus";
import { HeldContacts } from "../../components/HeldContacts";
import { CompanyLinks } from "../../components/CompanyLinks";
import { JobDiscoveryStatus } from "../../components/JobDiscoveryStatus";
import { OpenRolesTable } from "../../components/OpenRolesTable";
import { jobDiscoveryView, unknownAtsChip, type JobDiscoveryInput } from "../../jobDiscovery";
import { companyTypeLabel } from "./companyType";
import { acceptedDepthValue, describeField } from "./fieldGaps";
import { LimitedResearch } from "./LimitedResearch";

function provenanceTitle(p: ProvenanceValue<unknown>, supported?: boolean): string {
  const parts = [supported ? "Verified" : "Unverified"];
  if (p.fetched_at) parts.push(`Researched: ${new Date(p.fetched_at).toLocaleDateString()}`);
  if (p.url) parts.push(p.url);
  return parts.join(" | ");
}

function identityValue<T>(p: ProvenanceValue<T> | null | undefined): string | null {
  if (!p) return null;
  if (typeof p.value === "string") return p.value;
  if (p.value && typeof p.value === "object") {
    const hq = p.value as { city?: string; state?: string; country?: string };
    return [hq.city, hq.state, hq.country].filter(Boolean).join(", ") || null;
  }
  return null;
}

type Outcome = NonNullable<Detail["company"]["research_outcomes"]>[string];

/** One labelled fact in the header grid. */
function Fact({ icon, label, title, tone, children }: {
  icon: IconName;
  label: string;
  title?: string;
  tone?: "gap";
  children: React.ReactNode;
}) {
  return (
    <div className={`fact${tone ? ` fact--${tone}` : ""}`} title={title}>
      <dt><Icon name={icon} size={13} />{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

/** The headline field holds no value: show one found elsewhere in the research, or Not Found. */
function GapFact({ icon, label, outcome, depth, depthLabel, support }: {
  icon: IconName;
  label: string;
  outcome?: Outcome;
  depth?: { name: string; text: string } | null;
  depthLabel?: string;
  support?: Record<string, boolean>;
}) {
  if (depth) {
    const checked = support?.[depth.name] ? "Verified" : "Unverified";
    return (
      <Fact icon={icon} label={label} title={`${label}: ${depthLabel ?? depth.name}, ${checked}`}>
        {depth.text}<span className="fact-hint"> ({depthLabel ?? depth.name})</span>
      </Fact>
    );
  }
  const shown = describeField(outcome);
  if (shown.text) {
    return <Fact icon={icon} label={label} title={`${label}: ${shown.label}`}>{shown.text}</Fact>;
  }
  const missing = shown.label === "Not applicable" ? shown.label : "Not Found";
  return <Fact icon={icon} label={label} title={`${label}: ${missing}`} tone="gap">{missing}</Fact>;
}

interface Props {
  runId: string;
  domain: string;
  busy: boolean;
  onBack: () => void;
  onQualify: (domain: string) => void;
  onContacts: (domain: string) => void;
  onSuppress: (domain: string) => void;
}

const DISCOVERY_LABEL: Record<ContactDiscoveryStatus, string> = {
  verified_suitable: "Suitable contact with a confirmed email",
  suitable_unverified: "Suitable contact found, email needs manual verification",
  roles_unknown: "Contacts found, but their roles are unknown",
  unsuitable_only: "No suitable contact found (people found, none in recruiting)",
  none_found: "No contact found",
};

export function CompanyDetail({ runId, domain, busy, onBack, onQualify, onContacts, onSuppress }: Props) {
  const { data: detail, error: fetchError } = useCachedFetch<Detail>(
    `company-detail:${runId}:${domain}`,
    () => researchApi.companyDetail(runId, domain),
  );

  if (fetchError) return <p className="error-text">{String(fetchError)}</p>;
  if (!detail) return <CompanyDetailSkeleton />;

  const { company, score, qualification, qualification_attempt: qualAttempt, contacts, postings } = detail;
  const discovery = detail.contact_discovery;
  // Absent from an older Research: nothing is then called Verified.
  const support = detail.field_support ?? {};
  // The API lists only postings confirmed current; the ledger says how discovery concluded and what else it kept.
  const jobInput: JobDiscoveryInput = {
    hiring_signal: company.hiring_signal,
    job_discovery_method: company.job_discovery_method,
    job_discovery_notes: company.job_discovery_notes,
    research_outcomes: company.research_outcomes as Record<string, unknown> | null,
    verified: postings.length,
    source_access: detail.job_source_status?.access ?? null,
    reason: detail.job_source_status?.reasons?.jobs ?? null,
  };
  const unknownChip = unknownAtsChip({
    ats_provider: company.ats_provider,
    research_outcomes: company.research_outcomes as Record<string, unknown> | null,
    job_source_status: detail.job_source_status,
  });
  const jobView = jobDiscoveryView(jobInput);
  const qualificationFailed = !qualification && qualAttempt?.status === "failed";
  const withheld = withheldContactsMessage(detail);
  const dims = score ? Object.entries(score.dimensions) : [];
  const maxDim = dims.reduce((m, [, v]) => Math.max(m, v), 0) || 1;

  return (
    <>
      <button type="button" className="back-link" onClick={onBack}>
        <Icon name="chevronLeft" size={15} />
        Back to results
      </button>

      <header className="detail-head">
        <Avatar name={company.name || company.domain} size="lg" />
        <div className="detail-head-text">
          <div className="detail-title-row">
            <h1>{company.name || company.domain}</h1>
            <div className="detail-badges">
              {company.region && (
                <span className="meta-chip">
                  <Icon name="pin" size={14} />
                  {company.region}
                </span>
              )}
              {company.industry && (
                <span className="meta-chip" title={`Industry: ${support.industry ? "Verified" : "Unverified"}`}>
                  {company.industry}
                </span>
              )}
              {!company.ats_provider && company.hiring_signal === "unknown" ? (
                <span
                  className={`meta-chip${(detail.job_source_status?.reasons?.ats?.inaccessible ?? detail.job_source_status?.access)
                    ? " meta-chip--blocked" : ""}`}
                  title={unknownChip.title}
                  data-source-status={detail.job_source_status?.reasons?.ats?.code ?? detail.job_source_status?.access?.status}
                >
                  <Icon name="chart" size={14} />
                  {unknownChip.label}
                </span>
              ) : (
                <AtsBadge provider={company.ats_provider} method={company.job_discovery_method} />
              )}
              {detail.outreach_ready && (
                <span className="meta-chip meta-chip--ready" title="Scored and qualified in this run, adequately evidenced, with a contact email">
                  <Icon name="send" size={14} />
                  Outreach ready
                </span>
              )}
            </div>
          </div>

          {company.description && <p className="detail-description">{company.description}</p>}

          <LimitedResearch
            runId={runId}
            domain={domain}
            outcomes={company.research_outcomes as Record<string, unknown> | null | undefined}
          />

          <dl className="fact-grid">
            {company.employee_count ? (
              <Fact icon="users" label="Employees" title={provenanceTitle(company.employee_count, support.employee_range)}>
                {sizeText(company.employee_count)}
                {company.employee_count.range && <span className="fact-hint"> (stated band)</span>}
              </Fact>
            ) : (
              <GapFact icon="users" label="Employees" outcome={company.research_outcomes?.employee_range} />
            )}
            {company.revenue?.value ? (
              <Fact icon="briefcase" label="Revenue" title={provenanceTitle(company.revenue, support.revenue)}>
                {company.revenue.value}
              </Fact>
            ) : (
              <GapFact
                icon="briefcase" label="Revenue" outcome={company.research_outcomes?.revenue}
                depth={acceptedDepthValue(company.research_outcomes, ["arr"])} depthLabel="annual recurring revenue" support={support}
              />
            )}
            {company.funding?.value ? (
              <Fact icon="chart" label="Funding" title={provenanceTitle(company.funding, support.funding)}>
                {company.funding.value}
              </Fact>
            ) : (
              <GapFact
                icon="chart" label="Funding" outcome={company.research_outcomes?.funding}
                depth={acceptedDepthValue(company.research_outcomes, ["total_funding", "funding_rounds"])} support={support}
                depthLabel="total raised"
              />
            )}
            {company.headquarters && identityValue(company.headquarters) ? (
              <Fact icon="pin" label="Headquarters" title={provenanceTitle(company.headquarters, support.headquarters)}>
                {identityValue(company.headquarters)}
              </Fact>
            ) : (
              <GapFact icon="pin" label="Headquarters" outcome={company.research_outcomes?.headquarters} />
            )}
            {company.company_type && identityValue(company.company_type) ? (
              <Fact icon="building" label="Type" title={provenanceTitle(company.company_type, support.company_classification)}>
                {companyTypeLabel(identityValue(company.company_type))}
              </Fact>
            ) : (
              <GapFact icon="building" label="Type" outcome={company.research_outcomes?.company_classification} />
            )}
            {company.business_category && identityValue(company.business_category) ? (
              <Fact icon="target" label="Category" title={provenanceTitle(company.business_category, support.business_category)}>
                {identityValue(company.business_category)}
              </Fact>
            ) : (
              <GapFact icon="target" label="Category" outcome={company.research_outcomes?.business_category} />
            )}
          </dl>

          <CompanyLinks
            website={identityValue(company.website)}
            websiteTitle={company.website ? provenanceTitle(company.website, support.official_website) : undefined}
            careersUrl={company.careers_url}
            outcomes={company.research_outcomes}
          />
        </div>
        {score && (
          <div className="tier-callout">
            <div className="tier-callout-label">Tier {score.tier}</div>
            <div className="tier-callout-score">
              <Icon name="crown" size={19} />
              {score.score.toFixed(0)}
            </div>
          </div>
        )}
      </header>

      <div className="action-row detail-actions">
        <button type="button" className="primary" onClick={() => onQualify(company.domain)} disabled={busy}>
          <Icon name="sparkle" size={15} />
          Qualify with AI
        </button>
        <button type="button" onClick={() => onContacts(company.domain)} disabled={busy}>
          <Icon name="users" size={15} />
          Find contacts
        </button>
        <button type="button" className="danger" onClick={() => onSuppress(company.domain)} disabled={busy}>
          Suppress
        </button>
      </div>

      <HandoffStatus detail={detail} />

      <ResearchAssessmentPanel
        assessment={detail.research_assessment}
        outcomes={company.research_outcomes}
        support={support}
        researchEvidence={company.research_evidence}
      />

      <ResearchDossierPanel runId={runId} domain={domain} />

      <div className="detail-grid">
        <div className="card">
          <h3 className="card-title">
            <Icon name="target" size={16} />
            ICP Score
          </h3>
          <p className="card-sub">How well {company.name || company.domain} matches your ideal customer profile.</p>

          {score ? (
            <div className="score-ring-wrap">
              <div className="score-ring">
                <ScoreRing value={score.score} />
                <div className="score-ring-center">
                  <div className="score-ring-value">{score.score.toFixed(0)}</div>
                  <div className="score-ring-tier">Tier {score.tier}</div>
                </div>
              </div>
              <div className="breakdown-list">
                {dims.map(([name, value]) => (
                  <div className="breakdown-row" key={name}>
                    <span className="breakdown-label">{name.replace(/_/g, " ")}</span>
                    <span className="breakdown-pct">{value.toFixed(1)}</span>
                    <span className="dim-bar">
                      <span className="dim-bar-fill" style={{ width: `${(value / maxDim) * 100}%`, display: "block", height: "100%" }} />
                    </span>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <EmptyState icon="chart" message="No score for this company in the current run." />
          )}

          {score && score.explanation.length > 0 && (
            <div className="why-box">
              <div className="why-box-title">
                <Icon name="sparkle" size={15} />
                Why this score?
              </div>
              <ul className="why-list">
                {score.explanation.map((line, i) => (
                  <li key={i}>{line}</li>
                ))}
              </ul>
            </div>
          )}
        </div>

        <div className="card">
          <h3 className="card-title">
            <Icon name="lightbulb" size={16} />
            Pain summary
          </h3>
          <p className="card-sub">What they're likely struggling with and how to position.</p>

          {qualification ? (
            <>
              <div className="quote-box">{qualification.pain_summary}</div>
              <div className="angle-box">
                <div className="angle-title">
                  <Icon name="target" size={15} />
                  Outreach angle
                </div>
                <p className="angle-text">{qualification.recommended_angle}</p>
              </div>
              <p className="hint" style={{ marginTop: 12 }}>
                Generated by {qualification.model} · {relativeTime(qualification.qualified_at)}
              </p>
            </>
          ) : qualificationFailed ? (
            <>
              <EmptyState
                icon="info"
                message={`Qualification failed${qualAttempt?.error_reason ? ` (${qualAttempt.error_reason})` : ""} after ${qualAttempt?.attempt_count ?? 1} attempt${(qualAttempt?.attempt_count ?? 1) === 1 ? "" : "s"} · ${relativeTime(qualAttempt?.last_attempted_at ?? null)}. Not silently marked complete -- retry below.`}
              />
              {qualAttempt?.error_detail && (
                <p className="hint" style={{ marginTop: 4, wordBreak: "break-word" }}>{qualAttempt.error_detail}</p>
              )}
              <button
                type="button"
                className="primary"
                style={{ width: "100%", justifyContent: "center", marginTop: 12 }}
                onClick={() => onQualify(company.domain)}
                disabled={busy}
              >
                <Icon name="refresh" size={15} />
                Retry qualification
              </button>
            </>
          ) : (
            <>
              <EmptyState icon="lightbulb" message="Not qualified yet. Run AI qualification to generate a summary." />
              <button
                type="button"
                className="primary"
                style={{ width: "100%", justifyContent: "center" }}
                onClick={() => onQualify(company.domain)}
                disabled={busy}
              >
                <Icon name="sparkle" size={15} />
                Generate summary
              </button>
            </>
          )}
        </div>

        <div className="card">
          <h3 className="card-title">
            <Icon name="users" size={16} />
            Contacts
            {contacts.length > 0 && (
              <span className="tier-badge tier-A" style={{ marginLeft: "auto" }}>
                {contacts.length}
              </span>
            )}
          </h3>
          <p className="card-sub">Senior HR & talent contacts discovered for this domain.</p>
          {discovery && (
            <div className="drawer-panel" data-testid="contact-discovery">
              <p>
                <strong>{DISCOVERY_LABEL[discovery.discovery_status]}</strong>
                {discovery.contact_count > 0 &&
                  ` · ${discovery.suitable_count} of ${discovery.contact_count} suitable for recruiting, ${discovery.verified_count} with a confirmed address`}
              </p>
              <p className="hint">{discovery.next_action}</p>
            </div>
          )}

          {withheld ? (
            <HeldContacts runId={runId} domain={domain} message={withheld} />
          ) : contacts.length === 0 ? (
            <>
              <EmptyState icon="users" message="Contact needed: none found yet. The company still goes to Outreach and waits in Manual Review; a contact can be added there by hand." />
              <button
                type="button"
                style={{ width: "100%", justifyContent: "center" }}
                onClick={() => onContacts(company.domain)}
                disabled={busy}
              >
                <Icon name="search" size={15} />
                Find contacts
              </button>
            </>
          ) : (
            contacts.map((c) => (
              <div className="contact-card" key={c.email}>
                <div className="contact-head">
                  <Avatar name={`${c.first_name || ""} ${c.last_name || c.email}`.trim()} size="sm" />
                  <div>
                    <div className="contact-name">
                      {[c.first_name, c.last_name].filter(Boolean).join(" ") || c.email}
                    </div>
                    <div className="contact-role">{c.position || c.seniority || "—"}</div>
                  </div>
                </div>
                {c.why && (
                  <div className="contact-line">
                    <Icon name="check" size={14} />
                    {c.suitable === false ? "Not a recruiting role: " : ""}
                    {c.why}
                  </div>
                )}
                <div className="contact-line">
                  <Icon name="mail" size={14} />
                  <a href={`mailto:${c.email}`}>{c.email}</a>
                </div>
                {c.confidence !== null && (
                  <div className="contact-line">
                    <Icon name="check" size={14} />
                    Email confidence {c.confidence}%
                  </div>
                )}
                {c.linkedin_url && (
                  <div className="contact-line">
                    <Icon name="link" size={14} />
                    <a href={c.linkedin_url} target="_blank" rel="noreferrer">
                      LinkedIn profile
                    </a>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>

      <div className="card">
        <div className="run-card-head">
          <div>
            <h3 className="card-title">
              <Icon name="briefcase" size={16} />
              Open requisitions
            </h3>
            <p className="card-sub" style={{ marginBottom: 0 }}>
              Verified open roles at {company.name || company.domain}, each read from the employer&apos;s own source.
            </p>
          </div>
          <span className="run-badge" title="Open roles confirmed current on the employer's own source; only these are scored.">
            {postings.length} verified
          </span>
          {jobView.unverified > 0 && (
            <span className="run-badge" title="Leads from research or a search that no employer source confirmed. Kept for reference; never counted or scored.">
              {jobView.unverified} unverified (not counted)
            </span>
          )}
        </div>

        <JobDiscoveryStatus input={jobInput} view={jobView} />

        {postings.length === 0 ? (
          <EmptyState icon="briefcase" message="No verified open roles to list." />
        ) : (
          <OpenRolesTable postings={postings} companyName={company.name || company.domain} />
        )}
      </div>
    </>
  );
}

function ScoreRing({ value }: { value: number }) {
  const R = 58;
  const C = 2 * Math.PI * R;
  const pct = Math.max(0, Math.min(100, value)) / 100;
  return (
    <svg width="132" height="132" viewBox="0 0 132 132">
      <circle cx="66" cy="66" r={R} fill="none" stroke="var(--surface-sunken)" strokeWidth="13" />
      <circle
        cx="66"
        cy="66"
        r={R}
        fill="none"
        stroke="var(--mint)"
        strokeWidth="13"
        strokeLinecap="round"
        strokeDasharray={`${C * pct} ${C}`}
        transform="rotate(-90 66 66)"
      />
    </svg>
  );
}
