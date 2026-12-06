import { useEffect, useState } from "react";
import { researchApi, type FactReference, type ResearchDossier, type ResearchDossierEntry, type ResearchDossierSection } from "../agents/research";
import { EmptyState, Icon } from "./ui";

function statusTone(entry: ResearchDossierEntry): string {
  if (entry.tone === "verified") return "dossier-tone-verified";
  if (entry.tone === "carried") return "dossier-tone-carried";
  if (entry.tone === "rejected") return "dossier-tone-rejected";
  if (entry.tone === "not_applicable") return "dossier-tone-na";
  if (entry.tone === "unavailable") return "dossier-tone-unavailable";
  return "dossier-tone-neutral";
}

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    return value
      .map((item) => (typeof item === "object" && item !== null ? JSON.stringify(item) : String(item)))
      .join(", ");
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function dateText(value?: string | null): string | null {
  if (!value) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleDateString();
}

function Reference({ ref_ }: { ref_: FactReference }) {
  const when = dateText(ref_.updated) ?? dateText(ref_.published);
  return (
    <div className="dossier-detail-row">
      <span className="dossier-detail-key">{ref_.publisher ?? "Source"}</span>
      <div>
        <div>
          {ref_.url ? <a href={ref_.url} target="_blank" rel="noreferrer">{ref_.url}</a> : null}
          {" "}<span className="meta-chip">{ref_.publisher_kind_label}</span>
          {when && <span className="meta-chip">{ref_.updated ? "updated" : "published"} {when}</span>}
        </div>
        {ref_.page_passage ? (
          <blockquote className="dossier-excerpt" title="Text read from the cited page">{ref_.page_passage}</blockquote>
        ) : ref_.grounding_statement ? (
          <div className="dossier-entry-reason" title="The search provider's own wording; the page was not read">
            Search provider's statement (not a quotation, page not read): {ref_.grounding_statement}
          </div>
        ) : null}
        {ref_.reason && <div className="dossier-entry-reason">{ref_.reason}</div>}
      </div>
    </div>
  );
}

function Entry({ entry }: { entry: ResearchDossierEntry }) {
  const [open, setOpen] = useState(false);
  const hasDetails =
    Boolean(entry.references?.length || entry.source_url || entry.excerpt || entry.reason || (entry.conflicts && entry.conflicts.length) ||
      (entry.superseded && entry.superseded.length) || (entry.people && entry.people.length));
  return (
    <div className={`dossier-entry ${statusTone(entry)}`}>
      <div className="dossier-entry-head">
        <div className="dossier-entry-label">{entry.label}</div>
        <span className="dossier-status-chip" title={entry.reason || undefined}>
          {entry.status_label || entry.status}
        </span>
        {entry.grade && (
          <span className={`dossier-status-chip dossier-grade-${entry.grade}`} title={entry.grade_label}>
            {entry.grade}
          </span>
        )}
      </div>
      {entry.display && <div className="dossier-entry-display">{entry.display}</div>}
      {entry.value !== undefined && entry.value !== null && entry.value !== "" && (
        <div className="dossier-entry-value">{valueText(entry.value)}</div>
      )}
      {entry.reason && entry.tone !== "verified" && (
        <div className="dossier-entry-reason">{entry.reason}</div>
      )}
      {hasDetails && (
        <button type="button" className="dossier-toggle" onClick={() => setOpen((v) => !v)}>
          {open ? "Hide details" : "Show details"}
        </button>
      )}
      {open && (
        <div className="dossier-entry-details">
          {entry.grade_label && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Evidence</span>
              <span>{entry.grade_label}</span>
            </div>
          )}
          {entry.attribution_label && entry.attribution !== "none" && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Reported by</span>
              <span>{entry.attribution_label}</span>
            </div>
          )}
          {(entry.references ?? []).map((r, i) => <Reference key={i} ref_={r} />)}
          {!entry.references?.length && entry.source_url && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Source</span>
              <a href={entry.source_url} target="_blank" rel="noreferrer">{entry.source_url}</a>
            </div>
          )}
          {!entry.references?.length && entry.excerpt && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Excerpt</span>
              <blockquote className="dossier-excerpt">{entry.excerpt}</blockquote>
            </div>
          )}
          {entry.source_tier != null && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Source tier</span>
              <span>{entry.source_tier_label || entry.source_tier}</span>
            </div>
          )}
          {entry.confidence && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Confidence</span>
              <span>{entry.confidence}</span>
            </div>
          )}
          {entry.retrieved_at && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Retrieved</span>
              <span>{new Date(entry.retrieved_at).toLocaleString()}</span>
            </div>
          )}
          {Array.isArray(entry.conflicts) && entry.conflicts.length > 0 && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Conflicts</span>
              <pre className="dossier-pre">{JSON.stringify(entry.conflicts, null, 2)}</pre>
            </div>
          )}
          {Array.isArray(entry.superseded) && entry.superseded.length > 0 && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">Superseded</span>
              <pre className="dossier-pre">{JSON.stringify(entry.superseded, null, 2)}</pre>
            </div>
          )}
          {Array.isArray(entry.people) && entry.people.length > 0 && (
            <div className="dossier-detail-row">
              <span className="dossier-detail-key">People</span>
              <pre className="dossier-pre">{JSON.stringify(entry.people, null, 2)}</pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function Section({ section }: { section: ResearchDossierSection }) {
  const [open, setOpen] = useState(true);
  const coverage = section.coverage;
  return (
    <div className="card dossier-section">
      <button type="button" className="dossier-section-head" onClick={() => setOpen((v) => !v)}>
        <div>
          <h3 className="card-title">{section.title}</h3>
          {section.subtitle && <p className="card-sub">{section.subtitle}</p>}
        </div>
        {coverage && (
          <span className="dossier-coverage">
            {coverage.verified} verified · {coverage.carried} carried · {coverage.unavailable} unavailable
            {coverage.conflicting ? ` · ${coverage.conflicting} conflicting` : ""}
          </span>
        )}
      </button>
      {open && (
        <div className="dossier-entries">
          {section.entries.length === 0 ? (
            <EmptyState icon="search" message="No facts recorded for this section." />
          ) : (
            section.entries.map((entry, idx) => <Entry key={`${entry.field}-${idx}`} entry={entry} />)
          )}
        </div>
      )}
    </div>
  );
}

export function ResearchDossierPanel({
  runId,
  domain,
}: {
  runId: string;
  domain: string;
}) {
  const [dossier, setDossier] = useState<ResearchDossier | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    researchApi
      .companyDossier(runId, domain)
      .then((d) => {
        if (!cancelled) setDossier(d);
      })
      .catch((e) => {
        if (!cancelled) setError(String(e));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [runId, domain]);

  if (loading) return <div className="card"><p className="muted">Loading research dossier…</p></div>;
  if (error) return <div className="card"><p className="error-text">{error}</p></div>;
  if (!dossier) return <EmptyState icon="search" message="No research dossier is available for this company." />;

  return (
    <div className="research-dossier">
      <div className="card dossier-summary">
        <h3 className="card-title">
          <Icon name="star" size={16} />
          Company Research Dossier
        </h3>
        <p className="card-sub">
          {dossier.version} · generated {new Date(dossier.generated_at).toLocaleString()} ·{" "}
          {dossier.counts.verified} verified of {dossier.counts.facts} facts · {dossier.counts.sources} sources
          {dossier.counts.conflicting ? ` · ${dossier.counts.conflicting} conflicting` : ""}
        </p>
        {dossier.hiring_signals && dossier.hiring_signals.open_roles > 0 && (
          <div className="dossier-hiring">
            <h4>Current hiring ({dossier.hiring_signals.open_roles} verified open roles)</h4>
            <ul>
              {dossier.hiring_signals.functions.map((f) => (
                <li key={f.function}>
                  {f.function}: {f.open_roles} ({f.roles.slice(0, 3).map((r) => r.title).join("; ")})
                </li>
              ))}
            </ul>
            <p className="meta">{dossier.hiring_signals.note} {dossier.hiring_signals.staffing_need}.</p>
          </div>
        )}
        {dossier.limitations.length > 0 && (
          <ul className="dossier-limitations">
            {dossier.limitations.map((item, idx) => (
              <li key={idx}>{item}</li>
            ))}
          </ul>
        )}
      </div>

      {dossier.sections.map((section) => (
        <Section key={section.id} section={section} />
      ))}

      {dossier.conflicts.length > 0 && (
        <div className="card">
          <h3 className="card-title">Conflicts</h3>
          <pre className="dossier-pre">{JSON.stringify(dossier.conflicts, null, 2)}</pre>
        </div>
      )}

      {dossier.sources.length > 0 && (
        <div className="card">
          <h3 className="card-title">Sources ({dossier.sources.length})</h3>
          <ul className="dossier-sources">
            {dossier.sources.map((source, idx) => (
              <li key={idx}>
                {source.url ? (
                  <a href={source.url} target="_blank" rel="noreferrer">{source.title || source.url}</a>
                ) : (
                  <span>{source.title || "Unknown source"}</span>
                )}
                {source.source_tier_label && <span className="meta-chip">{source.source_tier_label}</span>}
                {source.count ? <span className="meta-chip">{source.count} fact(s)</span> : null}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
