import type { DeleteSummary } from "../deleteCompany";

interface Props {
  title: string;
  summary: DeleteSummary;
  confirmLabel: string;
  /** A request is in flight: both buttons wait. */
  busy?: boolean;
  /** The plan could not be loaded, or the last attempt failed. */
  error?: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}

function List({ heading, items, tone }: { heading: string; items: string[]; tone?: "keep" }) {
  if (items.length === 0) return null;
  return (
    <div className={`delete-impact-block${tone ? ` delete-impact-block--${tone}` : ""}`}>
      <h4>{heading}</h4>
      <ul>
        {items.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
    </div>
  );
}

/** The one confirmation both Delete company and Delete prospect use: what goes, what stays, what to read twice. */
export function DeleteConfirmModal({ title, summary, confirmLabel, busy, error, onConfirm, onCancel }: Props) {
  const loading = summary.loading && !error;
  const disabled = !!busy || summary.loading || !!summary.blocked;
  return (
    <div className="drawer-overlay" onClick={busy ? undefined : onCancel}>
      <div className="confirm-modal delete-impact" role="alertdialog" aria-label={title} onClick={(e) => e.stopPropagation()}>
        <h3>{title}</h3>
        <p>{summary.intro}</p>
        {loading ? (
          <p className="delete-impact-status" role="status">Checking what would be deleted…</p>
        ) : (
          <>
            <List heading="Will be deleted" items={summary.removes} />
            <List heading="Stays" items={summary.keeps} tone="keep" />
            {summary.warnings.length > 0 && (
              <div className="delete-impact-warning" role="alert">
                {summary.warnings.map((line) => (
                  <p key={line}>{line}</p>
                ))}
              </div>
            )}
            {summary.blocked && <p className="error-text" role="alert">{summary.blocked}</p>}
          </>
        )}
        {error && <p className="error-text" role="alert">{error}</p>}
        <p className="delete-impact-final">This cannot be undone.</p>
        <div className="action-row">
          <button type="button" onClick={onCancel} disabled={!!busy}>Cancel</button>
          <button type="button" className="danger" onClick={onConfirm} disabled={disabled}>
            {busy ? "Deleting…" : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
