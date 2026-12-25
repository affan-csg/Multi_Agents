import type { DatabaseUsage } from "./agents/research";

/** Same thresholds as the backend's db_usage.py. */
const WARN_SHARE = 0.6;
const ALERT_SHARE = 0.8;

export interface UsageOutlook {
  level: DatabaseUsage["level"];
  /** Projected month as a share of the plan's limit (1 = all of it); null before there is a projection. */
  egressShare: number | null;
  logShare: number | null;
}

/** Both databases against the plan's limits, which are shared by the whole organisation: the two projections are
 *  added up, so two halves that each look fine are still recognised as a full plan. */
export function usageOutlook(parts: DatabaseUsage[]): UsageOutlook {
  const projected = parts.filter((p) => p.projected_month);
  if (projected.length === 0 || projected.length < parts.length) {
    return { level: "unknown", egressShare: null, logShare: null };
  }
  const sum = (pick: (p: DatabaseUsage) => number) => projected.reduce((total, p) => total + pick(p), 0);
  const egressShare = sum((p) => p.projected_month!.egress_bytes) / projected[0].limits.egress_bytes;
  const logShare = sum((p) => p.projected_month!.log_bytes) / projected[0].limits.log_bytes;
  const share = Math.max(egressShare, logShare);
  return { level: share >= ALERT_SHARE ? "alert" : share >= WARN_SHARE ? "warn" : "ok", egressShare, logShare };
}

export function formatBytes(n: number): string {
  if (n < 1000) return `${n} B`;
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)} KB`;
  if (n < 1_000_000_000) return `${(n / 1_000_000).toFixed(1)} MB`;
  return `${(n / 1_000_000_000).toFixed(2)} GB`;
}

export function formatDuration(seconds: number): string {
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
  if (seconds < 172_800) return `${Math.round(seconds / 3600)} h`;
  return `${Math.round(seconds / 86_400)} days`;
}
