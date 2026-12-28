import { useEffect, useMemo, useRef, useState } from "react";
import {
  Area, AreaChart, Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer,
  Tooltip, XAxis, YAxis,
} from "recharts";
import {
  researchApi, type UsageSummary,
  type UsageGroupBy, type UsageLogPage, type UsageLogRow,
} from "../../agents/research";
import { outreachApi } from "../../agents/outreach";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import { ChartCardSkeleton, EmptyState, Icon, StatCard, formatDate } from "../../components/ui";
import {
  usd, num, combineGemini, combineGrounding, mergeBreakdown, retryOverheadPct,
  usageRange, percentChange, trend, unitCosts, usageAlerts, withSearches, runLabel, combineHistory,
  type Granularity, type UsageWindow,
} from "./aiUsage";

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

const WINDOW_OPTIONS: { key: UsageWindow; label: string }[] = [
  { key: "7d", label: "Last 7 Days" },
  { key: "30d", label: "Last 30 Days" },
  { key: "all", label: "All Time" },
  { key: "custom", label: "Custom Range" },
];

const GRANULARITY: { key: Granularity; label: string }[] = [
  { key: "day", label: "Daily" },
  { key: "week", label: "Weekly" },
  { key: "month", label: "Monthly" },
];

type LogFilters = { stage: string; model: string; domain: string; status: "" | "ok" | "failed" };
const NO_LOG_FILTERS: LogFilters = { stage: "", model: "", domain: "", status: "" };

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

  // Every saved run, newest first. The run filter is separate from the dates: a run keeps its requests
  // whenever they were made (later qualification and drafting included), and a date range narrows them.
  const { data: runsData } = useCachedFetch("ai-usage-runs", () => researchApi.getUsageRuns());
  const runs = useMemo(() => runsData ?? [], [runsData]);
  const [runId, setRunId] = useState("");
  const selectedRun = runs.find((r) => r.run_id === runId) ?? null;
  const latestRun = runs[0] ?? null;
  const datesChosen = useRef(false);

  function chooseRun(id: string) {
    setRunId(id);
    // The default "Last 30 Days" would hide an older run; a range the person picked stays.
    if (id && !datesChosen.current) setWindowFilter("all");
  }

  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [compare, setCompare] = useState(false);
  const [granularity, setGranularity] = useState<Granularity>("day");

  const range = useMemo(() => usageRange(windowFilter, { from, to }), [windowFilter, from, to]);
  const params = useMemo(
    () => ({ since: range.since, until: range.until, runId: runId || undefined }), [range, runId]);

  const kb = `${params.since ?? ""}:${params.until ?? ""}:${runId}`;
  const { data: research, loading: lr } = useCachedFetch<UsageSummary>(
    `ai-usage-research:${kb}:${groupBy}`, () => researchApi.getUsage({ ...params, groupBy }));
  const { data: outreach, loading: lo } = useCachedFetch<UsageSummary>(
    `ai-usage-outreach:${kb}:${groupBy}`, () => outreachApi.getUsage({ ...params, groupBy }));

  // The earlier period is read only when asked for: it is a second read of the usage table.
  const previous = compare && range.previous ? { ...range.previous, runId: params.runId } : undefined;
  const pk = previous ? `${previous.since}:${previous.until}:${runId}` : "off";
  const { data: beforeResearch } = useCachedFetch<UsageSummary | null>(
    `ai-usage-research-before:${pk}`,
    () => previous ? researchApi.getUsage(previous) : Promise.resolve(null));
  const { data: beforeOutreach } = useCachedFetch<UsageSummary | null>(
    `ai-usage-outreach-before:${pk}`,
    () => previous ? outreachApi.getUsage(previous) : Promise.resolve(null));

  const [log, setLog] = useState<UsageLogRow[]>([]);
  const [logCursor, setLogCursor] = useState<number | undefined>(undefined);
  const [logHasMore, setLogHasMore] = useState(false);
  const [logAgent, setLogAgent] = useState<"research" | "outreach">("research");
  const [logLoading, setLogLoading] = useState(false);
  const [logError, setLogError] = useState("");
  const [logFilters, setLogFilters] = useState<LogFilters>(NO_LOG_FILTERS);
  const logParams = {
    ...params,
    provider: "gemini",
    stage: logFilters.stage || undefined,
    model: logFilters.model || undefined,
    domain: logFilters.domain.trim() || undefined,
    success: logFilters.status === "" ? undefined : logFilters.status === "ok",
  };

  // Rows loaded for other filters or another range must not stay on screen.
  const logKey = `${logAgent}:${kb}:${JSON.stringify(logFilters)}`;
  useEffect(() => {
    setLog([]); setLogCursor(undefined); setLogHasMore(false); setLogError("");
  }, [logKey]);
  const shownKey = useRef(logKey);
  shownKey.current = logKey;

  async function loadLog(reset: boolean) {
    setLogLoading(true);
    setLogError("");
    const asked = logKey;
    try {
      const api = logAgent === "research" ? researchApi : outreachApi;
      const page: UsageLogPage = await api.getUsageLog({
        ...logParams, beforeId: reset ? undefined : logCursor, limit: 50,
      });
      if (asked !== shownKey.current) return;
      setLog((rows) => reset ? page.rows : [...rows, ...page.rows]);
      setLogCursor(page.next_before_id ?? undefined);
      setLogHasMore(page.has_more);
    } catch (e) {
      if (asked === shownKey.current) setLogError(e instanceof Error ? e.message : "Could not load the log.");
    } finally {
      setLogLoading(false);
    }
  }

  const filterBar = (
    <div className="filter-bar" style={{ marginBottom: 16 }}>
      <div className="filter-bar-row">
        <Icon name="filter" size={14} />
        <label>Research run{" "}
          <select aria-label="Research run" value={runId} style={{ width: "auto", maxWidth: 340 }}
            onChange={(e) => chooseRun(e.target.value)}>
            <option value="">All runs</option>
            {runs.map((r) => <option key={r.run_id} value={r.run_id}>{runLabel(r)}</option>)}
          </select>
        </label>
      </div>
      <div className="filter-bar-row">
        <div className="chip-row">
          <button type="button" disabled={!latestRun} title={latestRun ? undefined : "No research runs yet"}
            className={`chip${latestRun && runId === latestRun.run_id && windowFilter === "all" ? " chip-active" : ""}`}
            onClick={() => { if (latestRun) { setRunId(latestRun.run_id); setWindowFilter("all"); } }}>
            Latest Research Run
          </button>
          {WINDOW_OPTIONS.map((opt) => (
            <button key={opt.key} type="button"
              className={`chip${windowFilter === opt.key ? " chip-active" : ""}`}
              onClick={() => { datesChosen.current = true; setWindowFilter(opt.key); }}>
              {opt.label}
            </button>
          ))}
        </div>
      </div>
      <div className="filter-bar-row" style={{ gap: 12, flexWrap: "wrap" }}>
        {windowFilter === "custom" && (
          <>
            <label>From <input type="date" aria-label="From date" value={from} max={to || undefined}
              style={{ width: "auto" }} onChange={(e) => setFrom(e.target.value)} /></label>
            <label>To <input type="date" aria-label="To date" value={to} min={from || undefined}
              style={{ width: "auto" }} onChange={(e) => setTo(e.target.value)} /></label>
            <span className="card-sub">Your local days</span>
          </>
        )}
        <label>
          <input type="checkbox" checked={compare && !!range.previous} disabled={!range.previous}
            onChange={(e) => setCompare(e.target.checked)} /> Compare with previous period
        </label>
      </div>
    </div>
  );

  if ((lr && !research) || (lo && !outreach)) {
    return (<>{filterBar}<div className="chart-grid">
      <ChartCardSkeleton /><ChartCardSkeleton /><ChartCardSkeleton tall /></div></>);
  }

  const totals = combineGemini(research, outreach);
  const grounding = combineGrounding(research, outreach);

  if (totals.requests === 0) {
    return (<>{filterBar}<div className="card"><EmptyState icon="chart"
      message={runId
        ? `No Gemini usage recorded for this run${windowFilter === "all" ? "." : " in this date range — try All Time."}`
        : windowFilter === "all"
        ? "No Gemini usage recorded yet. Once the api_usage columns/table exist (migrations 020 / 019) and a research or drafting job runs, token and cost data appears here."
        : "No Gemini usage in this window — try a wider filter."} /></div></>);
  }

  const costSeries = trend(research, outreach, granularity);
  const units = unitCosts(research, outreach);
  const alerts = usageAlerts(research, outreach);
  const history = combineHistory(research, outreach);
  const filterOptions = (logAgent === "research" ? research : outreach)?.filter_options;

  const comparison = previous && beforeResearch && beforeOutreach ? (() => {
    const before = unitCosts(beforeResearch, beforeOutreach);
    const earlier = combineGemini(beforeResearch, beforeOutreach);
    const money = (v: number | null) => usd(v);
    return [
      { label: "Estimated cost (searches at list price)", now: units.totalUsd, then: before.totalUsd, show: money },
      { label: "API calls", now: totals.requests, then: earlier.requests, show: num },
      { label: "Search queries", now: totals.grounding_requests, then: earlier.grounding_requests, show: num },
      { label: "Tokens", now: totals.total_tokens, then: earlier.total_tokens, show: num },
      { label: "Companies researched", now: units.companies, then: before.companies, show: num },
      { label: "Qualified prospects", now: units.qualified, then: before.qualified, show: num },
      { label: "Drafts", now: units.drafts, then: before.drafts, show: num },
      { label: "Cost per researched company", now: units.perCompany, then: before.perCompany, show: money },
      { label: "Cost per qualified prospect", now: units.perQualified, then: before.perQualified, show: money },
      { label: "Cost per draft", now: units.perDraft, then: before.perDraft, show: money },
    ];
  })() : null;

  // Breakdown: merge both agents' rows for the chosen dimension, costliest first.
  const perThousand = grounding.per_thousand_after;
  const groupName = (group: string) => {
    const run = groupBy === "run" ? runs.find((r) => r.run_id === group) : undefined;
    if (group === "(none)") return "Not recorded";
    return run ? runLabel(run) : group;
  };
  const breakdown = mergeBreakdown(research, outreach)
    .map((r) => ({ ...r, total_usd: withSearches(r, perThousand) }))
    .sort((a, b) => b.total_usd - a.total_usd);
  const topCost = breakdown.slice(0, 10).map((r) => ({ group: groupName(r.group), cost: Number(r.total_usd.toFixed(6)) }));

  const dateDesc = windowFilter === "7d" ? "over the last 7 days"
    : windowFilter === "30d" ? "over the last 30 days"
    : windowFilter === "custom" && (from || to) ? `from ${from || "the start"} to ${to || "today"}`
    : "across all recorded history";
  const windowDesc = runId
    ? `for the run ${selectedRun ? runLabel(selectedRun) : runId}${windowFilter === "all" ? ", all dates" : `, ${dateDesc}`}`
    : dateDesc;

  const exportOpts = (kind: "log" | "summary", format: "csv" | "xlsx") => ({
    format, kind, groupBy, ...params, provider: "gemini",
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
          label="Estimated total cost (tokens + searches, list price)" />
        <StatCard icon="chart" tone="violet" value={usd(totals.est_cost_usd)} label="Estimated token cost" />
        <StatCard icon="database" tone="amber"
          value={grounding.priced ? usd(grounding.est_cost_usd) : "—"}
          label="Estimated search cost (list price)" />
        <StatCard icon="database" tone="mint" value={num(totals.grounding_requests)} label="Grounding requests" />
      </div>
      {(history.estimated > 0 || history.unpriced > 0) && (
        <div className="banner banner--info" style={{ marginBottom: 16 }} data-testid="usage-history">
          <Icon name="info" size={14} />
          <span>
            <strong>This range includes requests from before cost monitoring</strong>
            {history.until ? ` (up to ${history.until})` : ""}. {num(history.estimated)} of them have token
            totals but no recorded price: {usd(history.estimatedUsd)} of the token cost is estimated from those
            totals. Their searches were never recorded, so <strong>search cost and the total are
            understated</strong>.
            {history.unpriced > 0 && ` ${num(history.unpriced)} requests have no token counts at all.`}{" "}
            Averages use fully recorded requests only.
          </span>
        </div>
      )}
      {grounding.priced && grounding.requests > 0 && (
        <p className="card-sub" style={{ marginTop: -8, marginBottom: 16, fontSize: 12 }}>
          <strong>List price:</strong> {num(grounding.requests)} search queries at
          ${grounding.per_thousand_after.toFixed(2)}/1,000.{" "}
          {grounding.after_allowance_usd === null
            ? "The free monthly allowance belongs to the account, not to a run."
            : `If the whole free allowance (${num(grounding.free_requests_per_month)} queries a month) were
               still available to these requests, they would cost ${usd(grounding.after_allowance_usd)}; the
               account's other usage is not visible here.`}{" "}
          <strong>Actual charges</strong> are only in Google Cloud Billing.
        </p>
      )}

      <div className="stat-grid" style={{ marginBottom: 20 }}>
        <StatCard icon="chart" tone="accent" value={num(totals.requests)} label="API calls (attempts)" />
        <StatCard icon="refresh" tone="amber" value={num(totals.retry_attempts)}
          label={`Retry / repair attempts (${retryOverheadPct(totals)}% overhead)`} />
      </div>

      <div className="stat-grid" style={{ marginBottom: 8 }}>
        <StatCard icon="target" tone="violet" value={usd(units.perCompany)}
          label={`Per researched company (${num(units.companies)})`} />
        <StatCard icon="target" tone="mint" value={usd(units.perQualified)}
          label={`Per qualified prospect (${num(units.qualified)})`} />
        <StatCard icon="mail" tone="accent" value={usd(units.perDraft)}
          label={`Per generated draft (${num(units.drafts)})`} />
      </div>
      <p className="card-sub" style={{ marginBottom: 20, fontSize: 12 }}>
        Company and prospect averages divide all Research spend in this range (discovery, research, job search,
        qualification) by the companies researched or qualified in it. The draft average divides drafting and
        revision spend by companies drafted, per campaign. Searches are counted at list price.
      </p>

      {alerts.length > 0 && (
        <div className="banner banner--info" role="status" style={{ marginBottom: 20, display: "block" }}>
          <strong>Unusual usage</strong> (information only, nothing is stopped)
          <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
            {alerts.map((message) => <li key={message}>{message}</li>)}
          </ul>
        </div>
      )}

      {comparison && (
        <div className="card" style={{ marginBottom: 20 }}>
          <h3 className="card-title"><Icon name="chart" size={16} /> Compared with the previous period</h3>
          <div className="table-scroll">
            <table className="mini-table">
              <thead>
                <tr><th>Measure</th><th style={{ textAlign: "right" }}>This period</th>
                  <th style={{ textAlign: "right" }}>Previous</th><th style={{ textAlign: "right" }}>Change</th></tr>
              </thead>
              <tbody>
                {comparison.map((row) => {
                  const change = row.now == null || row.then == null ? null : percentChange(row.now, row.then);
                  return (
                    <tr key={row.label}>
                      <td>{row.label}</td>
                      <td style={{ textAlign: "right" }}>{row.show(row.now)}</td>
                      <td style={{ textAlign: "right" }}>{row.show(row.then)}</td>
                      <td style={{ textAlign: "right" }}>
                        {change == null ? "—" : `${change > 0 ? "+" : ""}${change}%`}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="card" style={{ marginBottom: 20 }}>
        <h3 className="card-title"><Icon name="chart" size={16} /> Estimated cost over time</h3>
        <div className="chip-row" style={{ marginBottom: 8 }}>
          {GRANULARITY.map((g) => (
            <button key={g.key} type="button" className={`chip${granularity === g.key ? " chip-active" : ""}`}
              onClick={() => setGranularity(g.key)}>{g.label}</button>
          ))}
        </div>
        <p className="card-sub">Estimated Gemini cost per agent (USD), searches at list price. Days are your local days; weeks start Monday.</p>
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
                <th style={{ textAlign: "right" }}>Token cost</th>
                <th style={{ textAlign: "right" }}>With searches</th>
              </tr>
            </thead>
            <tbody>
              {breakdown.map((r) => (
                <tr key={r.group}>
                  <td>{groupName(r.group)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.requests)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.total_tokens)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.thinking_tokens)}</td>
                  <td style={{ textAlign: "right" }}>{num(r.grounding_requests)}</td>
                  <td style={{ textAlign: "right" }}>{usd(r.est_cost_usd)}</td>
                  <td style={{ textAlign: "right" }}>{usd(r.total_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="card-sub" style={{ marginTop: 12 }}>
          Exports cover the chosen run and date range. Their total_cost_usd column includes searches at list price.
        </p>
        {([["Research", researchApi], ["Outreach", outreachApi]] as const).map(([name, api]) => (
          <div className="chip-row" key={name} style={{ marginTop: 6 }}>
            <span style={{ minWidth: 70 }}>{name}</span>
            {([["summary", "Summary"], ["log", "Detailed log"]] as const).map(([kind, what]) =>
              ([["csv", "CSV"], ["xlsx", "Excel"]] as const).map(([format, type]) => (
                <a key={`${kind}-${format}`} className="btn btn-sm" href={api.usageExportUrl(exportOpts(kind, format))}>
                  <Icon name="export" size={13} /> {what} {type}
                </a>
              )))}
          </div>
        ))}
      </div>

      <div className="card">
        <div className="card-head-row" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
          <h3 className="card-title" style={{ margin: 0 }}><Icon name="list" size={16} /> Request log</h3>
          <div className="chip-row">
            {(["research", "outreach"] as const).map((a) => (
              <button key={a} type="button"
                className={`chip${logAgent === a ? " chip-active" : ""}`}
                onClick={() => { setLogAgent(a); setLogFilters(NO_LOG_FILTERS); }}>
                {a === "research" ? "Research" : "Outreach"}
              </button>
            ))}
            <button type="button" className="chip" onClick={() => loadLog(true)} disabled={logLoading}>
              {logLoading && log.length === 0 ? "Loading…" : "Load"}
            </button>
          </div>
        </div>
        <p className="card-sub">Individual Gemini attempts (no prompt or response text is stored). Newest first.</p>
        <div className="chip-row" style={{ marginBottom: 12, gap: 8 }}>
          {([["stage", "All stages", filterOptions?.stages],
            ["model", "All models", filterOptions?.models]] as const).map(([key, all, options]) => (
            <select key={key} aria-label={all} value={logFilters[key]} style={{ width: "auto" }}
              onChange={(e) => setLogFilters({ ...logFilters, [key]: e.target.value })}>
              <option value="">{all}</option>
              {(options ?? []).map((o) => <option key={o} value={o}>{o}</option>)}
            </select>
          ))}
          <input aria-label="Company domain" placeholder="Company domain" list="usage-companies"
            value={logFilters.domain} style={{ width: 200 }}
            onChange={(e) => setLogFilters({ ...logFilters, domain: e.target.value })} />
          <datalist id="usage-companies">
            {(filterOptions?.companies ?? []).map((d) => <option key={d} value={d} />)}
          </datalist>
          <select aria-label="Any status" value={logFilters.status} style={{ width: "auto" }}
            onChange={(e) => setLogFilters({ ...logFilters, status: e.target.value as LogFilters["status"] })}>
            <option value="">Any status</option>
            <option value="ok">Succeeded</option>
            <option value="failed">Failed</option>
          </select>
          {(["csv", "xlsx"] as const).map((format) => (
            <a key={format} className="btn btn-sm" href={(logAgent === "research" ? researchApi : outreachApi)
              .usageExportUrl({ ...logParams, format, kind: "log" })}>
              <Icon name="export" size={13} /> Filtered {format === "csv" ? "CSV" : "Excel"}
            </a>
          ))}
        </div>
        {logError && <p className="card-sub" style={{ color: "#e0563f" }}>{logError}</p>}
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
                  <th style={{ textAlign: "right" }}>Token cost</th>
                  <th style={{ textAlign: "right" }}>With searches</th>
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
                    <td style={{ textAlign: "right" }}>{usd(withSearches(r, perThousand))}</td>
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
