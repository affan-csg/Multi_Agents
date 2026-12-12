import { jobDiscoveryView, readableNotes, type JobDiscoveryInput, type JobDiscoveryView } from "../jobDiscovery";

/** How job discovery concluded for one company: what was found, what was not, and why. */
export function JobDiscoveryStatus({ input, view }: { input: JobDiscoveryInput; view?: JobDiscoveryView }) {
  const shown = view ?? jobDiscoveryView(input);
  const notes = readableNotes(input.job_discovery_notes);
  return (
    <div className={`job-status job-status--${shown.tone}`} data-kind={shown.kind}>
      <p className="job-status-text">
        <strong>{shown.headline}.</strong> {shown.detail}
      </p>
      {shown.reasons.length > 0 && (
        <ul className="job-status-reasons">
          {shown.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      )}
      {notes && (
        <details className="job-status-notes">
          <summary>Discovery details</summary>
          <p className="assessment-muted">{notes}</p>
        </details>
      )}
    </div>
  );
}
