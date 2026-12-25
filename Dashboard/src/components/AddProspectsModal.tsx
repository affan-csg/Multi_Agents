import { useEffect, useMemo, useState } from "react";
import { outreachApi, type AddableProspects, type AddProspectsReport } from "../agents/outreach";
import { AddableList } from "./AddableList";
import { researchApi, type RunSummary } from "../agents/research";
import { addSummary } from "../addProspects";
import { useCachedFetch } from "../hooks/useCachedFetch";

interface Props {
  campaignId: string;
  campaignName: string;
  onClose: () => void;
  /** Called once with what the server did, so the board can refresh. */
  onAdded: (report: AddProspectsReport) => void;
}

/** "Add prospects" for ONE existing campaign: pick cached companies and put them in as Manual Review cards.
 *  Nothing is approved, moved to Pending or sent; a company that already has a card here is never touched. */
export function AddProspectsModal({ campaignId, campaignName, onClose, onAdded }: Props) {
  const [data, setData] = useState<AddableProspects | null>(null);
  const { data: runsData } = useCachedFetch<RunSummary[]>("research-runs", () => researchApi.listRuns());
  const runs = runsData ?? [];
  const [runId, setRunId] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [report, setReport] = useState<AddProspectsReport | null>(null);

  useEffect(() => {
    let alive = true;
    setData(null);
    setError(null);
    outreachApi
      .addableProspects(campaignId, runId || undefined)
      .then((d) => {
        if (!alive) return;
        setData(d);
        // A company another campaign already contacted is never pre-ticked: adding it must be a deliberate choice.
        setPicked(new Set(d.prospects.filter((p) => p.status === "addable" && !p.engaged_elsewhere).map((p) => p.domain)));
      })
      .catch((e) => alive && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      alive = false;
    };
  }, [campaignId, runId]);

  const rows = data?.prospects ?? [];
  const addableCount = useMemo(() => rows.filter((p) => p.status === "addable").length, [rows]);
  const toAdd = rows.filter((p) => p.status === "addable" && picked.has(p.domain)).map((p) => p.domain);

  function toggle(domain: string) {
    setPicked((cur) => {
      const next = new Set(cur);
      if (next.has(domain)) next.delete(domain);
      else next.add(domain);
      return next;
    });
  }

  async function add() {
    if (!toAdd.length) return;
    setAdding(true);
    setError(null);
    try {
      // Only companies the person ticked are named, so confirming the "already contacted elsewhere" ones is their choice.
      const result = await outreachApi.addProspectsToCampaign(campaignId, { domains: toAdd, confirm_engaged: true });
      setReport(result);
      onAdded(result);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setAdding(false);
    }
  }

  const summary = report ? addSummary(report) : null;

  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="recipient-modal" role="dialog" aria-label="Add prospects" onClick={(e) => e.stopPropagation()}>
        <h3>Add prospects to “{campaignName}”</h3>
        <p className="hint">
          Each company you add becomes a card in <strong>Manual Review</strong>: you review its contact, draft and approve it
          as usual. <strong>Nothing is approved or sent.</strong> A company that already has a card here is left as it is.
        </p>

        {!report && (
          <div className="field-group">
            <label>Research run</label>
            <select value={runId} onChange={(e) => setRunId(e.target.value)} disabled={adding}>
              <option value="">All cached prospects</option>
              {runs.map((r) => (
                <option key={r.run_id} value={r.run_id}>{r.label || r.run_id}</option>
              ))}
            </select>
          </div>
        )}

        {error && <p className="error-text">{error}</p>}
        {!data && !error && <p className="hint">Loading cached prospects…</p>}

        {data && !report && (
          <>
            <AddableList rows={rows} picked={picked} onToggle={toggle} disabled={adding} />
            {addableCount === 0 && rows.length > 0 && (
              <p className="hint">Nothing here can be added: every company already has a card, is queued elsewhere or is not eligible.</p>
            )}
          </>
        )}

        {summary && (
          <div role="status">
            {summary.lines.map((line) => (
              <p key={line} className={summary.tone === "success" ? "success-text" : "warning-text"}>{line}</p>
            ))}
          </div>
        )}

        <div className="action-row">
          <button type="button" onClick={onClose}>{report ? "Close" : "Cancel"}</button>
          {!report && (
            <button type="button" className="primary" onClick={add} disabled={adding || toAdd.length === 0}>
              {adding ? "Adding… (drafting each email)" : `Add ${toAdd.length || ""} to campaign`.replace("  ", " ")}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
