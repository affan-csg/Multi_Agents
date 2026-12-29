import { useRef, useState } from "react";
import { researchApi } from "../../agents/research";

/** Research's `_jobs_first` record: present and `limited` when the searches were left out. */
interface JobsFirstRecord {
  limited?: boolean;
  full_requested?: boolean;
  label?: string;
}

export function LimitedResearch({ runId, domain, outcomes }: {
  runId: string;
  domain: string;
  outcomes: Record<string, unknown> | null | undefined;
}) {
  const record = outcomes?._jobs_first as JobsFirstRecord | undefined;
  // One key per page view: a second click asks for the same job, never a second one.
  const key = useRef(`research-full:${domain}:${Date.now()}`);
  const [state, setState] = useState<"idle" | "sending" | "queued">("idle");
  const [error, setError] = useState<string | null>(null);

  if (!record?.limited && !record?.full_requested) return null;

  const start = async () => {
    setState("sending");
    setError(null);
    try {
      await researchApi.researchFully(runId, domain, key.current);
      setState("queued");
    } catch (e) {
      setState("idle");
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="card" role="status">
      <p>
        {record.label ?? "Full research was requested for this company."} Some fields were not searched for.
      </p>
      {state === "queued" ? (
        <p>Research queued. Reload this page after it finishes.</p>
      ) : (
        <button type="button" className="btn" disabled={state === "sending"} onClick={start}>
          {state === "sending" ? "Starting..." : "Research fully (uses paid searches)"}
        </button>
      )}
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}
