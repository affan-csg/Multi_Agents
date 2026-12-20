import { useState } from "react";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import {
  learningApi,
  type FeedbackExamples,
  type FeedbackItemDetail,
  type FeedbackItemRow,
  type FeedbackOverview,
  type FeedbackPatterns,
  type LifecycleSnapshot,
  type PromptUsage,
} from "../../agents/learning";
import { ChartCardSkeleton, EmptyState, Icon, StatCard, StatCardSkeleton } from "../../components/ui";
import {
  LINEAGE_LABEL,
  SNAPSHOT_LABEL,
  comparisonStatement,
  examplesStatement,
  outcomeLine,
  patternStatusLabel,
  pct,
  pipelineSteps,
  promptInclusion,
  snapshotMeta,
} from "../../feedbackLearning";

/** The "Feedback pipeline" tab of the Learning page: what is captured from human edits, what is learned from it, what
 *  actually reaches Gemini, and what the sent emails did. Read-only; every figure comes from the API and anything the
 *  data cannot support is stated as such. */
export function FeedbackPipelineSection() {
  const [selectedItem, setSelectedItem] = useState<string | null>(null);
  const overview = useCachedFetch("learning-feedback-overview", () => learningApi.feedbackOverview());
  const patterns = useCachedFetch("learning-feedback-patterns", () => learningApi.feedbackPatterns());
  const usage = useCachedFetch("learning-feedback-usage", () => learningApi.feedbackPromptUsage());
  const examples = useCachedFetch("learning-feedback-examples", () => learningApi.feedbackExamples());
  const items = useCachedFetch("learning-feedback-items", () => learningApi.feedbackItems(100));
  const detail = useCachedFetch(
    selectedItem ? `learning-feedback-item:${selectedItem}` : null,
    () => learningApi.feedbackItem(selectedItem as string),
  );

  if (overview.error) return <p className="error-text">{String(overview.error)}</p>;
  if (!overview.data) {
    return (
      <>
        <div className="stat-grid"><StatCardSkeleton /><StatCardSkeleton /><StatCardSkeleton /><StatCardSkeleton /></div>
        <ChartCardSkeleton tall />
      </>
    );
  }
  const o = overview.data;
  return (
    <>
      <FeedbackHeadline overview={o} usage={usage.data ?? undefined} />
      <OutcomesCard overview={o} patterns={patterns.data ?? undefined} />
      <LifecycleCard items={items.data ?? undefined} onSelect={setSelectedItem} />
      <PatternsCard patterns={patterns.data ?? undefined} overview={o} />
      <ExamplesCard examples={examples.data ?? undefined} overview={o} />
      <PromptUsageCard usage={usage.data ?? undefined} />
      {selectedItem && detail.data && <LifecycleDrawer detail={detail.data} onClose={() => setSelectedItem(null)} />}
    </>
  );
}

// --- headline -------------------------------------------------------------------------------------------------

export function FeedbackHeadline({ overview, usage }: { overview: FeedbackOverview; usage?: PromptUsage }) {
  const c = overview.capture;
  const steps = pipelineSteps(overview, usage);
  return (
    <>
      {overview.migration.message && (
        <div className="methodology-banner" role="alert">
          <span className="methodology-banner-icon"><Icon name="shieldCheck" size={17} /></span>
          <p><strong>{overview.migration.message}</strong></p>
        </div>
      )}
      <div className="stat-grid">
        <StatCard icon="edit" tone="accent" value={c.items_with_original_ai.toLocaleString()} label="Original AI drafts kept" />
        <StatCard icon="contact" tone="mint" value={c.items_with_typed_edit.toLocaleString()} label="Emails a person typed" />
        <StatCard icon="sparkle" tone="violet" value={overview.examples.eligible.toLocaleString()} label="Examples Gemini can use" />
        <StatCard icon="mail" tone="amber" value={overview.outcomes.sent.toLocaleString()} label="Sent emails tracked" />
      </div>
      <div className="card" style={{ marginBottom: 24 }}>
        <h3 className="card-title"><Icon name="brain" size={16} /> Does the loop actually work?</h3>
        <p className="card-sub">Each stage says whether it is working yet. Nothing is claimed that the data does not support.</p>
        <table className="data-table">
          <tbody>
            {steps.map((s) => (
              <tr key={s.key} data-state={s.state}>
                <td style={{ whiteSpace: "nowrap", fontWeight: 600 }}>{s.title}</td>
                <td><span className={`chip chip-static${s.state === "working" ? " chip-active" : ""}`}>{STATE_LABEL[s.state]}</span></td>
                <td>{s.text}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

const STATE_LABEL = { working: "Working", waiting: "Waiting for data", blocked: "Not running" } as const;

// --- outcomes -------------------------------------------------------------------------------------------------

export function OutcomesCard({ overview, patterns }: { overview: FeedbackOverview; patterns?: FeedbackPatterns }) {
  const o = overview.outcomes;
  const g = o.mature_by_lineage;
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title"><Icon name="mail" size={16} /> Sent emails and replies</h3>
      <p className="card-sub">
        Only emails that were actually sent have an outcome. Rates use sent emails at least {o.maturity_days} days old;
        newer ones are counted below but kept out of every rate. Being sent is not treated as success.
      </p>
      <div className="stat-grid">
        <StatCard icon="mail" tone="accent" value={o.sent} label="Sent" compact />
        <StatCard icon="clock" tone="amber" value={o.waiting_to_mature} label={`Too recent for a rate (<${o.maturity_days} days)`} compact />
        <StatCard icon="star" tone="mint" value={o.replied_so_far} label="Replied so far" compact />
        <StatCard icon="check" tone="violet" value={o.positive_so_far} label="Positive replies" compact />
      </div>
      <table className="data-table">
        <thead><tr><th>Group (sent {o.maturity_days}+ days ago)</th><th>Result</th></tr></thead>
        <tbody>
          <tr><td>All</td><td>{outcomeLine(o.mature_overall)}</td></tr>
          <tr><td>{LINEAGE_LABEL.edited}</td><td>{outcomeLine(g.edited)}</td></tr>
          <tr><td>{LINEAGE_LABEL.unedited_ai}</td><td>{outcomeLine(g.unedited_ai)}</td></tr>
          <tr><td>{LINEAGE_LABEL.unknown}</td><td>{outcomeLine(g.unknown)}</td></tr>
        </tbody>
      </table>
      {patterns && <p className="card-sub" style={{ marginTop: 12 }}>{comparisonStatement(patterns)}</p>}
    </div>
  );
}

// --- lifecycle: AI draft vs human edit ---------------------------------------------------------------------------

export function LifecycleCard({ items, onSelect }: { items?: FeedbackItemRow[]; onSelect: (id: string) => void }) {
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title"><Icon name="edit" size={16} /> Original AI draft vs human-edited email</h3>
      <p className="card-sub">Open an email to see every kept version side by side: AI draft, edit, approved, sent.</p>
      {!items ? <ChartCardSkeleton /> : items.length === 0 ? (
        <EmptyState icon="edit" message="No emails have a recorded lifecycle yet." />
      ) : (
        <table className="data-table">
          <thead><tr><th>Company</th><th>Stage</th><th>How the text came to be</th><th>Versions kept</th></tr></thead>
          <tbody>
            {items.map((i) => (
              <tr key={i.item_id} onClick={() => onSelect(i.item_id)} style={{ cursor: "pointer" }}>
                <td>{i.company}</td>
                <td>{i.stage}{i.sent ? " (sent)" : ""}</td>
                <td>{LINEAGE_LABEL[i.lineage]}{!i.original_ai_available && i.has_human_edit ? " · original AI draft not recorded" : ""}</td>
                <td>{i.kinds.map((k) => SNAPSHOT_LABEL[k]).join(" → ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

export function SnapshotBlock({ snapshot }: { snapshot: LifecycleSnapshot }) {
  return (
    <div style={{ marginBottom: 18 }}>
      <h3 className="card-title">{SNAPSHOT_LABEL[snapshot.kind]}</h3>
      <p className="card-sub">{snapshotMeta(snapshot)}</p>
      {snapshot.instruction && <p className="card-sub">Instruction: “{snapshot.instruction}”</p>}
      <p style={{ whiteSpace: "pre-wrap", fontWeight: 600 }}>{snapshot.subject}</p>
      <p style={{ whiteSpace: "pre-wrap" }}>{snapshot.body}</p>
    </div>
  );
}

export function LifecycleDrawer({ detail, onClose }: { detail: FeedbackItemDetail; onClose: () => void }) {
  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="drawer" onClick={(e) => e.stopPropagation()}>
        <button type="button" className="drawer-close" onClick={onClose} aria-label="Close"><Icon name="close" size={16} /></button>
        <h2>{detail.company}</h2>
        <p className="card-sub">{LINEAGE_LABEL[detail.lineage]} · stage {detail.stage}</p>
        {detail.notes.map((n) => <p key={n} className="card-sub" role="note">{n}</p>)}
        {detail.snapshots.map((s) => <SnapshotBlock key={s.snapshot_id} snapshot={s} />)}
        <h3 className="card-title">What changed between the AI draft and the human version</h3>
        {detail.compared ? (
          detail.detected_patterns.length ? <p>{detail.detected_patterns.map((p) => p.label).join(" · ")}</p>
            : <p className="card-sub">No named pattern was detected.</p>
        ) : <p className="card-sub">No comparison is possible: the original AI draft was not recorded for this email.</p>}
      </div>
    </div>
  );
}

// --- patterns --------------------------------------------------------------------------------------------------

export function PatternsCard({ patterns, overview }: { patterns?: FeedbackPatterns; overview: FeedbackOverview }) {
  if (!patterns) return <ChartCardSkeleton />;
  const min = overview.thresholds.min_edits_for_pattern;
  const h = patterns.style_human_written, a = patterns.style_unedited_ai;
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title"><Icon name="analytics" size={16} /> What people change when they edit</h3>
      <p className="card-sub">
        Compared across {patterns.edit_pairs} {patterns.edit_pairs === 1 ? "email" : "emails"} where both the original AI draft and the
        person's version are recorded. A habit is reported only with at least {min} edits and in at least {overview.thresholds.recurring_pattern_pct}% of them.
        These describe what reviewers do; they are not proof it improves replies.
      </p>
      {patterns.patterns.every((p) => p.count === 0) ? (
        <EmptyState icon="edit" message="No edit with a recorded AI draft yet." />
      ) : (
        <table className="data-table">
          <thead><tr><th>Pattern</th><th>Seen in</th><th>Share</th><th>Status</th></tr></thead>
          <tbody>
            {patterns.patterns.filter((p) => p.count > 0).map((p) => (
              <tr key={p.pattern_key}>
                <td>{p.label}</td><td>{p.count} of {p.n}</td><td>{pct(p.pct)}</td>
                <td>{patternStatusLabel(p.status, p.n, min)}{p.confidence ? ` · ${p.confidence} confidence` : ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {h.n > 0 && (
        <p className="card-sub" style={{ marginTop: 12 }}>
          Human-written emails ({h.n}): about {h.avg_words} words, {pct(h.pct_cta_question)} end with a question, {pct(h.pct_opening_specific)} open
          with something specific to the company, {pct(h.pct_uses_contractions)} use contractions.
          {a.n > 0 && ` Unedited AI emails (${a.n}): about ${a.avg_words} words, ${pct(a.pct_cta_question)} end with a question.`}
        </p>
      )}
    </div>
  );
}

// --- examples --------------------------------------------------------------------------------------------------

export function ExamplesCard({ examples, overview }: { examples?: FeedbackExamples; overview: FeedbackOverview }) {
  const [preview, setPreview] = useState<string | null>(null);
  const shown = useCachedFetch(
    preview ? `learning-feedback-preview:${preview}` : null,
    () => learningApi.feedbackExamplePreview(preview as string),
  );
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title"><Icon name="sparkle" size={16} /> Human-written examples</h3>
      <p className="card-sub">{examplesStatement(examples, overview)}</p>
      {!examples ? <ChartCardSkeleton /> : examples.eligible.length === 0 ? null : (
        <table className="data-table">
          <thead><tr><th>Company</th><th>Outcome on record</th><th>Words</th><th>Source</th><th /></tr></thead>
          <tbody>
            {examples.eligible.map((e) => (
              <tr key={e.item_id}>
                <td>{e.company}</td><td>{e.outcome_label}</td><td>{e.words}</td>
                <td>{e.backfilled ? "Existing email (kept from the database)" : "Captured live"}</td>
                <td><button type="button" className="methodology-banner-link" onClick={() => setPreview(e.item_id)}>What Gemini sees</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {examples && Object.keys(overview.examples.excluded).length > 0 && (
        <p className="card-sub" style={{ marginTop: 12 }}>
          Not used: {Object.entries(overview.examples.excluded).map(([reason, n]) => `${n} (${reason})`).join("; ")}.
        </p>
      )}
      {preview && shown.data && (
        <div className="drawer-overlay" onClick={() => setPreview(null)}>
          <div className="drawer" onClick={(e) => e.stopPropagation()}>
            <button type="button" className="drawer-close" onClick={() => setPreview(null)} aria-label="Close"><Icon name="close" size={16} /></button>
            <h2>What Gemini is shown</h2>
            <p className="card-sub">Redacted: company, contact, links, addresses, numbers and names are masked. [{shown.data.outcome_label}]</p>
            <p style={{ fontWeight: 600 }}>{shown.data.shown_subject}</p>
            <p style={{ whiteSpace: "pre-wrap" }}>{shown.data.shown_body}</p>
          </div>
        </div>
      )}
    </div>
  );
}

// --- insights and prompt use -----------------------------------------------------------------------------------

export function PromptUsageCard({ usage }: { usage?: PromptUsage }) {
  if (!usage) return <ChartCardSkeleton />;
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title"><Icon name="lightbulb" size={16} /> Insights and whether they reach Gemini</h3>
      <p className="card-sub">{usage.wording}</p>
      {usage.usage_logging.message && <p className="error-text">{usage.usage_logging.message}</p>}
      {usage.insights.length === 0 ? (
        <EmptyState icon="lightbulb" message="No insight has been computed yet." />
      ) : (
        <table className="data-table">
          <thead><tr><th>Insight</th><th>Status</th><th>Evidence</th><th>Gemini prompts</th></tr></thead>
          <tbody>
            {usage.insights.map((i) => (
              <tr key={i.pattern_key}>
                <td>{i.label}{i.prompt_line && <div className="card-sub">{i.prompt_line.replace(/^- /, "")}</div>}</td>
                <td>{i.status === "active" ? `Active · ${i.confidence} confidence` : "Not enough evidence yet"}</td>
                <td>{i.evidence_count}</td>
                <td>{promptInclusion(i)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
