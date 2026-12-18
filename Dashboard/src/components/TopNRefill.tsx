import { useMemo, useState } from "react";
import { researchApi, type RefillPlan } from "../agents/research";
import { useCachedFetch, invalidate } from "../hooks/useCachedFetch";
import {
  budgetText, canConfirm, candidateCostText, confirmLabel, doneText, emptyPlacesText, maxSearches, overBudget,
  refillErrorMessage,
} from "../topNRefill";
import { Icon } from "./ui";

interface Props {
  runId: string | null;
  /** A contact search was started for the added companies. */
  onSearchStarted: (jobId: string, total: number) => void;
  onDone: (message: string) => void;
}

/** Offers, only when a person chooses it, the next-ranked companies beside the "Contact needed" ones (which stay in the selection and go on to Outreach).
 *  Nothing is added and nothing is searched until the person confirms in the dialog, which shows every
 *  replacement and what each could cost in Hunter searches first. Renders nothing when no place is empty. */
export function TopNRefill({ runId, onSearchStarted, onDone }: Props) {
  const [open, setOpen] = useState(false);
  const active = runId && runId !== "all" ? runId : null;
  const { data: plan } = useCachedFetch<RefillPlan>(
    active ? `refill-plan:${active}` : null,
    () => researchApi.refillPlan(active as string),
  );
  if (!active || !plan || !plan.eligible || plan.open_slots === 0 || plan.needs_contact.length === 0) return null;

  return (
    <>
      <div className="qualify-failed-banner topn-refill-banner">
        <Icon name="info" size={16} />
        <span>{emptyPlacesText(plan)}</span>
        <button type="button" className="ghost" onClick={() => setOpen(true)} style={{ marginLeft: "auto" }}>
          Review replacements
        </button>
      </div>
      {open && (
        <RefillDialog
          runId={active}
          plan={plan}
          onClose={() => setOpen(false)}
          onSearchStarted={onSearchStarted}
          onDone={(message) => {
            setOpen(false);
            onDone(message);
          }}
        />
      )}
    </>
  );
}

function RefillDialog({ runId, plan, onClose, onSearchStarted, onDone }: Props & { runId: string; plan: RefillPlan; onClose: () => void }) {
  const [chosen, setChosen] = useState<Set<string>>(() => new Set(plan.candidates.map((c) => c.domain)));
  const [approved, setApproved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const needed = useMemo(() => maxSearches(plan.candidates, chosen), [plan.candidates, chosen]);
  // An approval covers the searches shown when it was ticked; with none left to approve it counts for nothing.
  const approvedNow = approved && needed > 0;

  const toggle = (domain: string) =>
    setChosen((prev) => {
      const next = new Set(prev);
      if (next.has(domain)) next.delete(domain);
      else next.add(domain);
      return next;
    });

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      const result = await researchApi.applyRefill(runId, [...chosen], approvedNow ? needed : 0);
      for (const key of ["refill-plan", "companies", "company-detail", "contacts", "research-analytics", "analytics"]) {
        invalidate(key);
      }
      if (result.job_id) onSearchStarted(result.job_id, result.search_domains.length);
      onDone(doneText(result.added.length, result.max_searches, !!result.job_id));
    } catch (e) {
      setError(refillErrorMessage(e));
      invalidate("refill-plan");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="drawer-overlay" onClick={busy ? undefined : onClose}>
      <div className="confirm-modal topn-refill-modal" onClick={(e) => e.stopPropagation()}>
        <h3>Fill the empty Top N places</h3>
        <p>
          {plan.needs_contact.length === 1 ? "This company has" : "These companies have"} no usable email yet
          (they stay in the selection and wait in Outreach's Manual Review for a contact): {plan.needs_contact.join(", ")}.
          If you would rather also work further down the ranking, the companies below can be added beside the selection,
          which is not changed.
        </p>
        <table className="topn-refill-table">
          <thead>
            <tr><th /><th>Rank</th><th>Company</th><th>Score</th><th>Hunter cost</th></tr>
          </thead>
          <tbody>
            {plan.candidates.map((c) => (
              <tr key={c.domain}>
                <td>
                  <input type="checkbox" checked={chosen.has(c.domain)} onChange={() => toggle(c.domain)}
                         aria-label={`Add ${c.name || c.domain}`} />
                </td>
                <td>#{c.rank}</td>
                <td title={c.note}>{c.name || c.domain}<span className="topn-refill-domain">{c.domain}</span></td>
                <td>{c.score !== null ? Math.round(c.score) : "—"}{c.tier ? ` · Tier ${c.tier}` : ""}</td>
                <td>{candidateCostText(c)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {plan.skipped.length > 0 && (
          <p className="hint topn-refill-skipped">
            Passed over: {plan.skipped.map((s) => `${s.name || s.domain} (${s.reason})`).join("; ")}.
          </p>
        )}
        <p className={overBudget(plan.hunter, needed) ? "error-text" : "hint"}>{budgetText(plan.hunter, needed)}</p>
        {needed > 0 && (
          <label className="topn-refill-approve">
            <input type="checkbox" checked={approved} onChange={(e) => setApproved(e.target.checked)} />
            I approve up to {needed} Hunter search{needed === 1 ? "" : "es"} for the companies selected above. Nothing is
            searched until I confirm.
          </label>
        )}
        {error && <p className="error-text">{error}</p>}
        <div className="action-row">
          <button type="button" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="primary" onClick={confirm} disabled={busy || !canConfirm(plan, chosen, approvedNow)}>
            {busy ? "Adding…" : confirmLabel(chosen.size, needed)}
          </button>
        </div>
      </div>
    </div>
  );
}
