import { researchApi, type DatabaseUsage } from "../agents/research";
import { outreachApi } from "../agents/outreach";
import { formatBytes, formatDuration, usageOutlook } from "../databaseUsage";
import { useCachedFetch } from "../hooks/useCachedFetch";
import { Icon } from "./ui";

const percent = (share: number) => `${(share * 100).toFixed(share < 0.1 ? 1 : 0)}%`;

/** Supabase requests and bytes, as counted by the server itself. Shown so a costly read is noticed in a day rather
 *  than on the monthly bill. A warning here never pauses anything. */
export function DatabaseUsageCard() {
  const { data: research } = useCachedFetch<DatabaseUsage>("database-usage:research", () => researchApi.databaseUsage());
  const { data: outreach } = useCachedFetch<DatabaseUsage>("database-usage:outreach", () => outreachApi.databaseUsage());
  if (!research || !outreach) return null;
  return <DatabaseUsageView research={research} outreach={outreach} />;
}

export function DatabaseUsageView({ research, outreach }: { research: DatabaseUsage; outreach: DatabaseUsage }) {
  const outlook = usageOutlook([research, outreach]);
  const rows = [
    ...research.tables.map((t) => ({ ...t, project: "Research" })),
    ...outreach.tables.map((t) => ({ ...t, project: "Outreach" })),
  ].sort((a, b) => b.bytes - a.bytes).slice(0, 6);

  return (
    <div className="card" style={{ marginBottom: 20 }}>
      <h3 className="card-title">
        <Icon name="database" size={16} />
        Database usage
      </h3>
      <p className="card-sub">
        Supabase requests by this server since it started ({formatDuration(Math.min(research.since_seconds, outreach.since_seconds))} ago).
        The Research worker is counted separately, in its own log; Supabase’s usage page has the billed totals.
      </p>
      {outlook.egressShare === null || outlook.logShare === null ? (
        <p className="hint">A monthly projection appears after the server has been up for an hour.</p>
      ) : (
        <p className={outlook.level === "ok" ? "hint" : "hint warn"} role={outlook.level === "ok" ? undefined : "status"}>
          At this rate a month uses {percent(outlook.egressShare)} of the free egress and {percent(outlook.logShare)} of
          the free logs (estimate).
          {outlook.level === "alert" && " That is close to the limit: check the tables below."}
        </p>
      )}
      <table className="data-table">
        <thead>
          <tr><th>Table</th><th>Database</th><th>Requests</th><th>Data</th></tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={`${r.project}:${r.table}`}>
              <td>{r.table}</td>
              <td>{r.project}</td>
              <td>{r.requests.toLocaleString()}</td>
              <td>{formatBytes(r.bytes)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
