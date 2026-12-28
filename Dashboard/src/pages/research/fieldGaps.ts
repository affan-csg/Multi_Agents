/**
 * What a reader is told about a researched field: Verified, Unverified or Not Found.
 *
 * Verified only when the API says the accepted value's evidence supports it
 * (`field_support`). Anything else with a value, including a candidate kept on
 * its field, is Unverified. A field with no value is Not Found. Display only: the stored status is
 * what scoring and the hand-off keep reading.
 */
import type { OutcomeCandidate } from "../../agents/research";

export interface FieldOutcome {
  status?: string;
  value?: unknown;
  candidate?: OutcomeCandidate;
  discovery_hint?: string;
}

export type FieldLabel = "Verified" | "Unverified" | "Not Found" | "Not applicable";

export interface FieldDisplay {
  label: FieldLabel;
  /** A value that was found but is not stored on the company, so the page has to show it from here. */
  text: string | null;
}

const STORED = new Set(["accepted_and_mapped", "carried_forward"]);

export function candidateText(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    const parts = value.map(candidateText).filter((v): v is string => Boolean(v));
    return parts.length ? parts.join(", ") : null;
  }
  if (typeof value === "object") {
    const record = value as Record<string, unknown>;
    if (typeof record.name === "string") {
      return typeof record.title === "string" && record.title ? `${record.name} (${record.title})` : record.name;
    }
    const parts = Object.values(record).map(candidateText).filter((v): v is string => Boolean(v));
    return parts.length ? parts.join(", ") : null;
  }
  return null;
}

export function describeField(outcome?: FieldOutcome | null, supported = false): FieldDisplay {
  const status = outcome?.status;
  if (status === "not_applicable") return { label: "Not applicable", text: null };
  if (status && STORED.has(status)) return { label: supported ? "Verified" : "Unverified", text: null };
  const candidate = outcome?.candidate;
  const text = (candidate?.shape_valid === false ? null : candidateText(candidate?.value))
    ?? candidateText(outcome?.discovery_hint);
  return text ? { label: "Unverified", text } : { label: "Not Found", text: null };
}

/** The first of these depth fields that holds an accepted value, shown when the headline field is empty. */
export function acceptedDepthValue(
  outcomes: Record<string, FieldOutcome> | undefined,
  names: string[],
): { name: string; text: string } | null {
  for (const name of names) {
    const outcome = outcomes?.[name];
    if (outcome?.status === "accepted_and_mapped") {
      const text = candidateText(outcome.value);
      if (text) return { name, text };
    }
  }
  return null;
}
