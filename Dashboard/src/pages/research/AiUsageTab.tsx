import { useMemo, useState } from "react";
import {
  Area, AreaChart, Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer,
  Tooltip, XAxis, YAxis,
} from "recharts";
import {
  researchApi, type RunSummary, type UsageSummary,
  type UsageGroupBy, type UsageLogPage, type UsageLogRow,
} from "../../agents/research";
import { outreachApi } from "../../agents/outreach";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import { ChartCardSkeleton, EmptyState, Icon, StatCard, formatDate } from "../../components/ui";
import { usd, num, combineGemini, combineGrounding, mergeBreakdown, retryOverheadPct } from "./aiUsage";

// AI Usage & Token Monitoring: Gemini token consumption and ESTIMATED cost
// across BOTH agents (Research + Outreach). Cost is an estimate from the
// configurable price list, never actual Vertex billing -- said so plainly below.

const AXIS = { stroke: "#8e96a8", fontSize: 12 };
const GRID = "#e8eaee";
const tooltipStyle = {
  background: "#fff", border: "1px solid #e8eaee", borderRadius: 10,
  boxShadow: "0 4px 14px rgba(20,23,41,.1)", fontSize: 13,
};
const RESEARCH_COLOR = "#5145e8";
const OUTREACH_COLOR = "#2d9cdb";

type UsageWindow = "latest_run" | "7d" | "30d" | "all";
const WINDOW_OPTIONS: { key: UsageWindow; label: string }[] = [
  { key: "latest_run", label: "Latest Research Run" },
  { key: "7d", label: "Last 7 Days" },
  { key: "30d", label: "Last 30 Days" },
  { key: "all", label: "All Time" },
];

const GROUP_OPTIONS: { key: UsageGroupBy; label: string }[] = [
  { key: "stage", label: "Stage" },
  { key: "model", label: "Model" },
  { key: "agent", label: "Agent" },
  { key: "company", label: "Company" },
  { key: "campaign", label: "Campaign" },
  { key: "run", label: "Run" },
  { key: "day", label: "Day" },
];


export function AiUsageTab() {
  const [windowFilter, setWindowFilter] = useState<UsageWindow>("30d");
  const [groupBy, setGroupBy] = useState<UsageGroupBy>("stage");

  const { data: runsData } = useCachedFetch<RunSummary[]>("research-runs", () => researchApi.listRuns());
  const latestRun = useMemo(() => {
    const runs = runsData ?? [];
    return runs.length ? runs.reduce((a, b) => (a.started_at > b.started_at ? a : b)) : null;
  }, [runsData]);

  const params = useMemo(() => {
    if (windowFilter === "latest_run") return latestRun ? { since: latestRun.started_at } : {};
    if (windowFilter === "7d") return { hours: 24 * 7 };
    if (windowFilter === "30d") return { hours: 24 * 30 };
    return {};
  }, [windowFilter, latestRun]);

  const kb = `${windowFilter}:${params.since ?? ""}:${params.hours ?? ""}`;
  const { data: research, loading: lr } = useCachedFetch<UsageSummary>(
    `ai-usage-research:${kb}:${groupBy}`, () => researchApi.getUsage({ ...params, groupBy }));
  const { data: outreach, loading: lo } = useCachedFetch<UsageSummary>(
    `ai-usage-outreach:${kb}:${groupBy}`, () => outreachApi.getUsage({ ...params, groupBy }));

  const [log, setLog] = useState<UsageLogRow[]>([]);
  const [logCursor, setLogCursor] = useState<number | undefined>(undefined);
  const [logHasMore, setLogHasMore] = useState(false);
  const [logAgent, setLogAgent] = useState<"research" | "outreach">("research");
  const [logLoading, setLogLoading] = useState(false);

  async function loadLog(reset: boolean) {
    setLogLoading(true);
    try {
      const api = logAgent === "research" ? researchApi : outreachApi;
      const page: UsageLogPage = await api.getUsageLog({
        ...params, beforeId: reset ? undefined : logCursor, limit: 50,
      });
      setLog(reset ? page.rows : [...log, ...page.rows]);
      setLogCursor(page.next_before_id ?? undefined);
      setLogHasMore(page.has_more);
    } finally {
      setLogLoading(false);
    }
  }

  const filterBar = (
    <div className="filter-bar" style={{ marginBottom: 16 }}>
      <div className="filter-bar-row">
        <Icon name="filter" size={14} />
        <div className="chip-row">
          {WINDOW_OPTIONS.map((opt) => (
            <button key={opt.key} type="button"
              className={`chip${windowFilter === opt.key ? " chip-active" : ""}`}
              onClick={() => setWindowFilter(opt.key)}
              disabled={opt.key === "latest_run" && !latestRun}
              title={opt.key === "latest_run" && !latestRun ? "No research runs yet" : undefined}>
              {opt.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  );

  if ((lr || lo) && !research && !outreach) {
    return (<>{filterBar}<div className="chart-grid">
      <ChartCardSkeleton /><ChartCardSkeleton /><ChartCardSkeleton tall /></div></>);
  }

  const totals = combineGemini(research, outreach);
  const grounding = combineGrounding(research, outreach);

  if (totals.requests === 0) {
    return (<>{filterBar}<div className="card"><EmptyState icon="chart"
      message={windowFilter === "all"
        ? "No Gemini usage recorded yet. Once the api_usage columns/table exist (migrations 020 / 019) and a research or drafting job runs, token and cost data appears here."
        : "No Gemini usage in this window — try a wider filter."} /></div></>);
  }

  // Cost over time: one row per date, a series per agent.
  const byDate = new Map<string, Record<string, number>>();
  for (const [agent, data] of [["research", research], ["outreach", outreach]] as const) {
    for (const b of data?.providers?.gemini?.daily ?? []) {
      const row = byDate.get(b.date) ?? ({ date: b.date } as unknown as Record<string, number>);
      row[agent] = (row[agent] ?? 0) + (b.est_cost_usd ?? 0);
      byDate.set(b.date, row);
    }
  }
  const costSeries = Array.from(byDate.values()).sort((a, b) =>
    String(a.date).localeCompare(String(b.date)));

  // Breakdown: merge both agents' rows for the chosen dimension, costliest first.
  const breakdown = mergeBreakdown(research, outreach);
  const topCost = breakdown.slice(0, 10).map((r) => ({ group: r.group, cost: Number(r.est_cost_usd.toFixed(6)) }));

  // Per-unit estimates.
  const companies = research?.breakdown && groupBy === "company"
    ? research.breakdown.length : undefined;
  const draftingCost = breakdown.filter((r) => r.group.startsWith("draft") || r.group === "drafting")
    .reduce((s, r) => s + r.est_cost_usd, 0);

  const windowDesc = windowFilter === "latest_run" && latestRun
    ? `since the latest research run (${formatDate(latestRun.started_at)})`
    : windowFilter === "7d" ? "over the last 7 days"
    : windowFilter === "30d" ? "over the last 30 days" : "across all recorded history";

  const exportOpts = (kind: "log" | "summary", format: "csv" | "xlsx") => ({
    format, kind, groupBy, ...params,
  });

  return (
    <>
      {filterBar}
      <div className="banner banner--info" style={{ marginBottom: 16 }}>
        <Icon name="info" size={14} />
        <span>
          Costs are <strong>estimates</strong> from the configurable price list
          {research?.pricing_version ? ` (pricing ${research.pricing_version})` : ""}, not actual Vertex AI
          billing. Token counts are measured from Gemini's usage metadata. Gemini is the only model used.
        </span>
      </div>
      <p className="card-sub" style={{ marginTop: -4, marginBottom: 16 }}>
        Gemini token consumption and estimated cost across the Research and Outreach agents, {windowDesc}.
        {totals.dropped > 0 && (
          <span style={{ color: "#e0563f" }}> {totals.dropped.toLocaleString()} usage record(s) dropped
          (tracking queue full) — counts below slightly understate actual usage.</span>
        )}
      </p>

      <div className="stat-grid" style={{ marginBottom: 20 }}>
        <StatCard icon="chart" tone="accent"
          value={usd(totals.est_cost_usd + (grounding.priced ? grounding.est_cost_usd : 0))}
          label="Estimated total cost (tokens + grounding)" />
        <StatCard icon="chart" tone="violet" value={usd(totals.est_cost_usd)} label="Estimated token cost" />
        <StatCard icon="database" tone="amber"
          value={grounding.priced ? usd(grounding.est_cost_usd) : "—"}
          label="Estimated grounding cost (monthly)" />
        <StatCard icon="database" tone="mint" value={num(totals.grounding_requests)} label="Grounding requests" />
      </div>
      {grounding.priced && grounding.requests > 0 && (
        <p className="card-sub" style={{ marginTop: -8, marginBottom: 16, fontSize: 12 }}>
          Grounding (Google Search) is the largest Vertex line item and is billed{" "}
          <strong>per query, with {num(grounding.free_requests_per_month)} free per calendar month</strong>{" "}
          (shared across Gemini 3 models): {num(grounding.requests)} queries across{" "}
          {num(grounding.months_covered)} month{grounding.months_covered === 1 ? "" : "s"},{" "}
          {num(grounding.free_allowance_total)} free, {num(grounding.billable_requests)} billable at{" "}
          ${grounding.per_thousand_after.toFixed(2)}/1,000. The allowance is applied{" "}
          <strong>once per month</strong>, so a multi-month range frees it each month; a partial month
          still frees the whole monthly allowance.
        </p>
      )}

      <div className="stat-grid" style={{ marginBottom: 20 }}>
        <StatCard icon="chart" tone="accent" value={num(totals.requests)} label="API calls (attempts)" />
        <StatCard icon="refresh" tone="amber" value={num(totals.retry_attempts)}
          label={`Retry / repair attempts (${retryOverheadPct(totals)}% overhead)`} />
        <StatCard icon="target" tone="violet"
          value={companies && totals.est_cost_usd ? usd(totals.est_cost_usd / Math.max(companies, 1)) : "—"}
          label="Est. cost per company (group by Company)" />
        <StatCard icon="mail" tone="mint" value={usd(draftingCost || null)} label="Est. drafting cost" />
      </div>

      <div className="card" style={{ marginBottom: 20 }}>
        <h3 className="card-title"><Icon name="chart" size={16} /> Estimated cost over time</h3>
        <p className="card-sub">Daily estimated Gemini cost per agent (USD).</p>
        {costSeries.length === 0 ? (
          <EmptyState icon="chart" message="Not enough history yet to chart." />
        ) : (
          <ResponsiveContainer width="100%" height={260}>
            <AreaChart data={costSeries} margin={{ top: 4, right: 8, bottom: 4, left: -6 }}>
              <CartesianGrid stroke={GRID} vertical={false} />
              <XAxis dataKey="date" tickLine={false} axisLine={false} tick={{ ...AXIS, fontSize: 11 }} />
              <YAxis tickLine={false} axisLine={false} tick={AXIS}
                tickFormatter={(v) => `$${Number(v).toFixed(2)}`} />
              <Tooltip contentStyle={tooltipStyle} formatter={(v) => usd(Number(v))} />
              <Legend wrapperStyle={{ fontSize: 12 }} />
              <Area type="monotone" dataKey="research" stackId="1" stroke={RESEARCH_COLOR} fill={RESEARCH_COLOR} fillOpacity={0.18} />
              <Area type="monotone" dataKey="outreach" stackId="1" stroke={OUTREACH_COLOR} fill={OUTREACH_COLOR} fillOpacity={0.18} />
            </AreaChart>
          </ResponsiveContainer>
        )}
      </div>

      <div className="card" style={{ marginBottom: 20 }}>
        <div className="card-head-row" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
          <h3 className="card-title" style={{ margin: 0 }}><Icon name="chart" size={16} /> Breakdown &amp; most expensive</h3>
          <div className="chip-row">
            {GROUP_OPTIONS.map((g) => (
              <button key={g.key} type="button"
                className={`chip${groupBy === g.key ? " chip-active" : ""}`}
                onClick={() => setGroupBy(g.key)}>{g.label}</button>
            ))}
          </div>
        </div>
        {topCost.length > 0 && (
          <ResponsiveContainer width="100%" height={Math.max(160, topCost.length * 28)}>
            <BarChart data={topCost} layout="vertical" margin={{ top: 4, right: 16, bottom: 4, left: 8 }}>
              <CartesianGrid stroke={GRID} horizontal={false} />
              <XAxis type="number" tickLine={false} axisLine={false} tick={AXIS}
                tickFormatter={(v) => `$${Number(v).toFixed(2)}`} />
              <YAxis type="category" dataKey="group" width={140} tickLine={false} axisLine={false} tick={{ ...AXIS, fontSize: 11 }} />
              <Tooltip contentStyle={tooltipStyle} formatter={(v) => usd(Number(v))} />
              <Bar dataKey="cost" fill={RESEARCH_COLOR} radius={[0, 4, 4, 0]} />
            </BarChart>
          </ResponsiveContainer>
        )}
        <div className="table-scroll" style={{ marginTop: 12 }}>
          <table className="mini-table">
            <thead>
              <tr>
                <th>{GROUP_OPTIONS.find((g) => g.key === groupBy)?.label}</th>
                <th style={{ textAlign: "right" }}>Calls</th>
                <th style={{ textAlign: "right" }}>Tokens</th>
                <th style={{ textAlign: "right" }}>Thinking</th>
                <th style={{ textAlign: "right" }}>Grounding</th>
                <th style={{ textAlign: "right" }}>Est. cost</th>
              </tr>
            </thead>
            <tbody>
              {breakdown.map((r) => (
                <tr key={r.group}>
                  <td>{r.group}</td>
                  <td style={{ textAlign: "right" }}>{num(r.requests)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.total_tokens)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.thinking_tokens)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.grounding_requests)}</td>
                  <td style={{ textAlign: "right" }}>{usd(r.est_cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="chip-row" style={{ marginTop: 12 }}>
          <a className="btn btn-sm" href={researchApi.usageExportUrl(exportOpts("summary", "csv"))}>
            <Icon name="export" size={13} /> Summary CSV
          </a>
          <a className="btn btn-sm" href={researchApi.usageExportUrl(exportOpts("summary", "xlsx"))}>
            <Icon name="export" size={13} /> Summary Excel
          </a>
          <a className="btn btn-sm" href={researchApi.usageExportUrl(exportOpts("log", "csv"))}>
            <Icon name="export" size={13} /> Full log CSV (Research)
          </a>
          <a className="btn btn-sm" href={outreachApi.usageExportUrl(exportOpts("log", "csv"))}>
            <Icon name="export" size={13} /> Full log CSV (Outreach)
          </a>
        </div>
      </div>

      <div className="card">
        <div className="card-head-row" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
          <h3 className="card-title" style={{ margin: 0 }}><Icon name="list" size={16} /> Request log</h3>
          <div className="chip-row">
            {(["research", "outreach"] as const).map((a) => (
              <button key={a} type="button"
                className={`chip${logAgent === a ? " chip-active" : ""}`}
                onClick={() => { setLogAgent(a); setLog([]); setLogCursor(undefined); }}>
                {a === "research" ? "Research" : "Outreach"}
              </button>
            ))}
            <button type="button" className="chip" onClick={() => loadLog(true)} disabled={logLoading}>
              {logLoading && log.length === 0 ? "Loading…" : "Load"}
            </button>
          </div>
        </div>
        <p className="card-sub">Individual Gemini attempts (no prompt or response text is stored). Newest first.</p>
        {log.length === 0 ? (
          <EmptyState icon="list" message="Choose an agent and press Load to page through individual requests." />
        ) : (
          <div className="table-scroll">
            <table className="mini-table">
              <thead>
                <tr>
                  <th>Time</th><th>Stage</th><th>Model</th><th>Company</th>
                  <th style={{ textAlign: "right" }}>Tokens</th>
                  <th style={{ textAlign: "right" }}>Think</th>
                  <th style={{ textAlign: "right" }}>Ground</th>
                  <th style={{ textAlign: "center" }}>Try</th>
                  <th style={{ textAlign: "center" }}>OK</th>
                  <th style={{ textAlign: "right" }}>Est. cost</th>
                </tr>
              </thead>
              <tbody>
                {log.map((r) => (
                  <tr key={r.id}>
                    <td title={r.created_at}>{formatDate(r.created_at)}</td>
                    <td>{r.stage ?? r.call_kind}</td>
                    <td>{r.model ?? "—"}</td>
                    <td>{r.domain ?? "—"}</td>
                    <td style={{ textAlign: "right" }}>{num(r.total_tokens)}</td>
                    <td style={{ textAlign: "right" }}>{num(r.thinking_tokens)}</td>
                    <td style={{ textAlign: "right" }}>{num(r.grounding_requests)}</td>
                    <td style={{ textAlign: "center" }}>{r.attempt_no ?? 1}</td>
                    <td style={{ textAlign: "center", color: r.success ? "#23c08b" : "#e0563f" }}>
                      {r.success ? "✓" : "✗"}
                    </td>
                    <td style={{ textAlign: "right" }}>{usd(r.est_cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {logHasMore && (
          <button type="button" className="btn btn-sm" style={{ marginTop: 12 }}
            onClick={() => loadLog(false)} disabled={logLoading}>
            {logLoading ? "Loading…" : "Load more"}
          </button>
        )}
      </div>
    </>
  );
}
