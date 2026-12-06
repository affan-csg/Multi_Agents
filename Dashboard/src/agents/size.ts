import type { ProvenanceValue } from "./research";

/** Text for a headcount: the stated band ("500–999") or the number. */
export function sizeText(p: ProvenanceValue<number> | null | undefined): string {
  if (!p) return "";
  const r = p.range;
  if (r && r.min != null) {
    if (r.max == null) return `${r.min.toLocaleString()}+`;
    if (r.max !== r.min) return `${r.min.toLocaleString()}–${r.max.toLocaleString()}`;
  }
  return typeof p.value === "number" ? p.value.toLocaleString() : String(p.value ?? "");
}
