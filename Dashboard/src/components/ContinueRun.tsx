import { useState } from "react";
import { researchApi, type AdvanceOverview, type AdvancePlan, type AdvanceTiers } from "../agents/research";
import { useCachedFetch, invalidate } from "../hooks/useCachedFetch";
import { canContinue, limitValue, outsideNotice, planSummary, showContinue } from "../continueRun";
import { Icon } from "./ui";

interface Props {
  runId: string | null;
  /** A job was started to continue the run. */
  onStarted: (jobId: string, total: number) => void;
}

const TIER_LABEL: Record<AdvanceTiers, string> = { A: "Tier A", AB: "Tier A + B", ABC: "Tier A + B + C" };

/** For a run that stopped after scoring (Top N 0): choose the tiers and a limit, then qualify, find contacts and
 *  create the campaign without repeating research. Nothing is spent until the person confirms in the dialog. */
export function ContinueRun({ runId, onStarted }: Props) {
  const [open, setOpen] = useState(false);
  const active = runId && runId !== "all" ? runId : null;
  const { data: plan } = useCachedFetch<AdvanceOverview>(
    active ? `advance-plan:${active}` : null,
    () => researchApi.advanceOverview(active as string),
  );
  if (!active || !plan) return null;
  const outside = outsideNotice(plan);
  const notice = outside && (
    <div className="qualify-failed-banner">
      <Icon name="info" size={16} />
      <span>{outside}</span>
    </div>
  );
  if (!showContinue(plan)) return notice;

  return (
    <>
      {notice}
      <div className="qualify-failed-banner">
        <Icon name="info" size={16} />
        <span>
          {plan.recorded
            ? `This run selected ${plan.selected} ${plan.selected === 1 ? "company" : "companies"}. Continue it to finish any missing qualification, contacts or campaign cards.`
            : "This run has not selected any company yet. Choose who advances to qualification, contacts and a campaign."}{" "}
          Research is not repeated.
        </span>
        <button type="button" className="ghost" onClick={() => setOpen(true)} style={{ marginLeft: "auto" }}>
          Continue run
        </button>
      </div>
      {open && (
        <ContinueDialog
          runId={active}
          initial={plan}
          onClose={() => setOpen(false)}
          onStarted={(jobId, total) => {
            setOpen(false);
            onStarted(jobId, total);
          }}
        />
      )}
    </>
  );
}

function ContinueDialog({ runId, initial, onClose, onStarted }: {
  runId: string;
  initial: AdvanceOverview;
  onClose: () => void;
  onStarted: (jobId: string, total: number) => void;
}) {
  const [tiers, setTiers] = useState<AdvanceTiers | "">(initial.original_tiers ?? "");
  const [limit, setLimit] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const cap = limitValue(limit);
  const fixed = initial.recorded;              // a selection is recorded once: nothing left to choose
  const ready = fixed || (tiers !== "" && cap !== null);
  const chosenTiers = fixed || tiers === "" ? undefined : tiers;
  const chosenLimit = fixed ? undefined : cap ?? undefined;
  const { data: plan, error: planError, loading } = useCachedFetch<AdvancePlan>(
    ready ? `advance-plan:${runId}:${chosenTiers ?? "recorded"}:${chosenLimit ?? "all"}` : null,
    () => researchApi.advancePlan(runId, chosenTiers, chosenLimit),
  );
  const current = ready ? plan : null;

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      const result = await researchApi.startAdvance(runId, chosenTiers, chosenLimit);
      invalidate("advance-plan");
      onStarted(result.job_id, result.companies);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="drawer-overlay" onClick={busy ? undefined : onClose}>
      <div className="confirm-modal topn-refill-modal" onClick={(e) => e.stopPropagation()}>
        <h3>Continue this run</h3>
        <p>
          {fixed
            ? "The selection is already recorded; only missing steps run."
            : initial.original_tiers
            ? `The run was started with ${TIER_LABEL[initial.original_tiers]}.`
            : "This run recorded no tier choice, so choose one."}{" "}
          Can be selected: {initial.available.A} Tier A, {initial.available.B} Tier B, {initial.available.C} Tier C.
        </p>
        {!fixed && (
          <>
            <div className="field-row">
              <div className="field-group">
                <label htmlFor="continue-tiers">Tiers</label>
                <select id="continue-tiers" value={tiers} onChange={(e) => setTiers(e.target.value as AdvanceTiers | "")}>
                  <option value="">Choose tiers…</option>
                  <option value="A">Tier A</option>
                  <option value="AB">Tier A + B</option>
                  <option value="ABC">Tier A + B + C</option>
                </select>
              </div>
              <div className="field-group">
                <label htmlFor="continue-limit">Top N limit</label>
                <input id="continue-limit" type="number" min={1} value={limit} placeholder="No limit"
                       onChange={(e) => setLimit(e.target.value)} />
              </div>
            </div>
            {cap === null && <p className="error-text">The limit must be a whole number of at least 1.</p>}
          </>
        )}
        {current && (
          <>
            <p className="hint">{planSummary(current)}</p>
            {current.companies.length > 0 && (
              <table className="topn-refill-table">
                <thead><tr><th>Company</th><th>Tier</th><th>Score</th></tr></thead>
                <tbody>
                  {current.companies.map((c) => (
                    <tr key={c.domain}>
                      <td>{c.name || c.domain}<span className="topn-refill-domain">{c.domain}</span></td>
                      <td>{c.tier}</td>
                      <td>{c.score !== null ? Math.round(c.score) : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
        <p className="hint">
          This uses Gemini and Hunter credits and drafts one email per company. Nothing is approved or sent. The
          selection is recorded once and cannot be changed afterwards.
        </p>
        {(error || planError) && <p className="error-text">{error || planError?.message}</p>}
        <div className="action-row">
          <button type="button" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="primary" onClick={confirm} disabled={busy || !ready || loading || !canContinue(current)}>
            {busy ? "Starting…" : "Continue run"}
          </button>
        </div>
      </div>
    </div>
  );
}
