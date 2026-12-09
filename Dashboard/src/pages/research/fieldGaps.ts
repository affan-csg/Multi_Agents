/**
 * How a researched field that has no verified value is shown.
 *
 * A field can be empty for five different reasons and a reader needs to tell
 * them apart: the value was found but not yet verified, it was found and
 * refused, the provider failed to answer, nothing was found after searching,
 * or the field has not been researched. A found value is always shown, never
 * hidden because it is unverified, and never presented as a fact.
 */
import type { OutcomeCandidate } from "../../agents/research";

export interface GapOutcome {
  status?: string;
  reason?: string;
  reason_code?: string;
  value?: unknown;
  candidate?: OutcomeCandidate;
}

export type GapKind =
  | "candidate"       // found, not yet verified
  | "refused"         // found, refused on its merits
  | "provider_failed" // the provider gave no answer
  | "not_found"       // searched, nothing supported
  | "not_researched"
  | "carried"
  | "hint";

export interface Gap {
  kind: GapKind;
  label: string;
  /** The value found, when there is one. */
  text: string | null;
}

/** Rejections that mean "could not be tied to a source", not "was wrong". */
const UNVERIFIED_CODES = new Set([
  "grounding_unavailable", "url_not_in_grounding", "segment_does_not_state_claim",
  "claim_not_in_excerpt", "validation_failed", "rejected",
]);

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

export function describeGap(outcome?: GapOutcome | null): Gap {
  const status = outcome?.status;
  const text = candidateText(outcome?.candidate?.value);
  if (status === "found_but_rejected") {
    const code = outcome?.candidate?.reason_code || outcome?.reason_code || "";
    if (text) {
      return UNVERIFIED_CODES.has(code)
        ? { kind: "candidate", label: "Found, not yet verified", text }
        : { kind: "refused", label: "Found, refused by validation", text };
    }
    return { kind: "refused", label: "Needs review", text: null };
  }
  if (status === "not_returned") return { kind: "provider_failed", label: "Provider failure: no answer", text: null };
  if (status === "searched_but_not_found") return { kind: "not_found", label: "Not found", text: null };
  if (status === "carried_forward") return { kind: "carried", label: "Stored from an earlier run", text: null };
  if (status === "discovery_hint_unverified") return { kind: "hint", label: "Unverified discovery hint", text: null };
  if (status === "not_searched") return { kind: "not_researched", label: "Not researched", text: null };
  return { kind: "not_found", label: "Not available", text: null };
}

/** The first of these depth fields that holds an accepted value, shown when the headline field is empty. */
export function acceptedDepthValue(
  outcomes: Record<string, GapOutcome> | undefined,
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
