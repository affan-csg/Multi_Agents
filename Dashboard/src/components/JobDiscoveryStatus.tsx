import { isWebAddress, jobDiscoveryView, readableNotes, type JobDiscoveryInput, type JobDiscoveryView } from "../jobDiscovery";

/** How job discovery concluded for one company: what was found, what was not, and why. */
export function JobDiscoveryStatus({ input, view }: { input: JobDiscoveryInput; view?: JobDiscoveryView }) {
  const shown = view ?? jobDiscoveryView(input);
  const notes = readableNotes(input.job_discovery_notes);
  return (
    <div className={`job-status job-status--${shown.tone}`} data-kind={shown.kind}>
      <p className="job-status-text">
        <strong>{shown.headline}.</strong> {shown.detail}
      </p>
      {shown.access && (
        <p className="job-status-access" data-source-status={shown.access.status}>
          <strong>{shown.access.label}</strong>
          {shown.access.http_status ? ` (HTTP ${shown.access.http_status})` : ""} at{" "}
          {isWebAddress(shown.access.url) ? (
            <a href={shown.access.url} target="_blank" rel="noreferrer noopener">{shown.access.url}</a>
          ) : (
            shown.access.url
          )}
          {shown.access.urls.length > 1 && (
            <span className="assessment-muted"> and {shown.access.urls.length - 1} more address{shown.access.urls.length === 2 ? "" : "es"}</span>
          )}
        </p>
      )}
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
