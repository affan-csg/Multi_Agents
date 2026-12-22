import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  LabelList,
  Legend,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import { outreachApi, type Campaign, type OutreachAnalytics, type Stage } from "../../agents/outreach";
import { ChartCardSkeleton, EmptyState, Icon, StatCard } from "../../components/ui";
import { SegmentBar } from "../../components/SegmentBar";
import {
  FUNNEL_ORDER, STAGE_COLOR, STAGE_LABEL, deliverySegments, sentSoFar, share, type PipelineCounts,
} from "../../outreachAnalytics";
import { AnalyticsDashboard } from "./AnalyticsDashboard";

const TIER_COLORS: Record<string, string> = {
  A: "#5145e8",
  B: "#23c08b",
  C: "#8b83f0",
  D: "#c9cdd8",
};

const SOURCE_LABEL: Record<string, string> = {
  pain_summary: "Pain summary",
  recommended_angle: "Recommended angle",
  research_data: "Research data (LLM)",
  web_search: "Web search (LLM)",
  template_only: "Generic template",
  revision: "Manually edited",
  not_drafted: "Not drafted yet",
};

const SOURCE_COLORS: Record<string, string> = {
  pain_summary: "#5145e8",
  recommended_angle: "#23c08b",
  research_data: "#4f7df3",
  web_search: "#0ea5a0",
  template_only: "#c9cdd8",
  revision: "#8b5cf6",
  not_drafted: "#e8a33d",
};

const AXIS = { stroke: "#8e96a8", fontSize: 12 };
const GRID = "#e8eaee";

const tooltipStyle = {
  background: "#fff",
  border: "1px solid #e8eaee",
  borderRadius: 10,
  boxShadow: "0 4px 14px rgba(20,23,41,.1)",
  fontSize: 13,
};

interface PageProps {
  campaignId: string | "all";
  campaigns: Campaign[];
  onCampaignChange: (id: string | "all") => void;
}

/** Outreach → Analytics: sending-account / campaign / booking dashboard (see
 *  AnalyticsDashboard.tsx) with the pipeline view beneath its Overview tab. */
export function Analytics({ campaignId, campaigns, onCampaignChange }: PageProps) {
  const campaignLabel =
    campaignId === "all" ? "All campaigns" : campaigns.find((c) => c.campaign_id === campaignId)?.name || campaignId;
  return (
    <>
      <Head label={campaignLabel} />
      <AnalyticsDashboard
        campaignId={campaignId}
        campaigns={campaigns}
        onCampaignChange={onCampaignChange}
        renderPipeline={(counts, filteredByAccount) => (
          <PipelineOverview campaignId={campaignId} counts={counts} filteredByAccount={filteredByAccount} />
        )}
      />
    </>
  );
}

/** The funnel, its tiles and delivery health come from `counts` -- the same
 *  summary (and the same account + campaign filters) as the Overview above.
 *  Only the prospect-profile charts (personalization, tiers, industries) are
 *  read from /analytics, which knows the prospects; they follow the campaign
 *  filter and cover every account. */
function PipelineOverview({
  campaignId, counts, filteredByAccount,
}: {
  campaignId: string | "all";
  counts: PipelineCounts;
  filteredByAccount: boolean;
}) {
  const { stages, prospects } = counts;

  if (prospects === 0) {
    return (
      <div className="card">
        <EmptyState
          icon="chart"
          message={
            filteredByAccount
              ? "No prospects for this account in this scope."
              : campaignId === "all" ? "No campaigns have any prospects yet." : "This campaign has no prospects yet."
          }
        />
      </div>
    );
  }

  // Every stage in board order (send errors last), with a share of all prospects.
  const funnel = FUNNEL_ORDER.map((stage) => ({
    stage,
    count: stages[stage],
    label: `${stages[stage].toLocaleString()} · ${share(stages[stage], prospects)}`,
  }));
  const sent = sentSoFar(stages);
  const attempts = sent + stages.failed;

  return (
    <>
      <div className="stat-grid stat-grid--four">
        <StatCard icon="users" tone="accent" value={prospects.toLocaleString()} label="Prospects in scope" />
        <StatCard icon="info" tone="amber" value={stages.needs_review.toLocaleString()} label="Needs review" />
        <StatCard icon="send" tone="accent" value={stages.pending.toLocaleString()} label="Approved, waiting to send" />
        <StatCard icon="check" tone="mint" value={sent.toLocaleString()} label="Sent so far" />
      </div>

      <div className="chart-grid">
        <div className="card chart-wide">
          <h3 className="card-title">
            <Icon name="chart" size={16} />
            Pipeline funnel
          </h3>
          <p className="card-sub">
            Where each of the {prospects.toLocaleString()} prospects is right now: the campaign board's columns, plus
            send errors. "Failed (not interested)" is the board's Failed column; "Send error" is an email the mail
            server rejected.
          </p>
          <ResponsiveContainer width="100%" height={funnel.length * 38 + 24}>
            <BarChart data={funnel} layout="vertical" margin={{ top: 4, right: 72, bottom: 4, left: 8 }}>
              <CartesianGrid stroke={GRID} horizontal={false} />
              <XAxis type="number" tickLine={false} axisLine={false} tick={AXIS} allowDecimals={false} />
              <YAxis
                type="category"
                dataKey="stage"
                tickFormatter={(s) => STAGE_LABEL[s as Stage] ?? s}
                tickLine={false}
                axisLine={false}
                tick={{ ...AXIS, fontSize: 12, fill: "#3b4256" }}
                width={170}
                interval={0}
              />
              <Tooltip
                contentStyle={tooltipStyle}
                cursor={{ fill: "rgba(81,69,232,.06)" }}
                formatter={(v) => [`${v} (${share(Number(v), prospects)})`, "Prospects"]}
                labelFormatter={(s) => STAGE_LABEL[s as Stage] ?? s}
              />
              <Bar dataKey="count" radius={[0, 6, 6, 0]} maxBarSize={26} minPointSize={2}>
                {funnel.map((s) => (
                  <Cell key={s.stage} fill={STAGE_COLOR[s.stage]} />
                ))}
                <LabelList dataKey="label" position="right" style={{ fill: "#3b4256", fontSize: 12, fontWeight: 600 }} />
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>

        <div className="card">
          <h3 className="card-title">
            <Icon name="close" size={16} />
            Delivery health
          </h3>
          <p className="card-sub">
            {attempts === 0
              ? "Nothing has been sent yet."
              : stages.failed === 0
                ? `Every one of the ${attempts.toLocaleString()} send attempts was accepted by the mail server.`
                : `${stages.failed.toLocaleString()} of ${attempts.toLocaleString()} send attempts were rejected by the mail server.`}{" "}
            A prospect who declined is not a send error: see Failed (not interested) in the funnel.
          </p>
          <SegmentBar segments={deliverySegments(sent, stages.failed)} label="Send attempts" />
        </div>

        <ProspectProfile campaignId={campaignId} filteredByAccount={filteredByAccount} />
      </div>
    </>
  );
}

/** Personalization source, tier mix and industries of the prospects in the
 *  selected campaign(s). */
function ProspectProfile({ campaignId, filteredByAccount }: { campaignId: string | "all"; filteredByAccount: boolean }) {
  const { data, error } = useCachedFetch<OutreachAnalytics>(
    `outreach-analytics:${campaignId}`,
    () => outreachApi.analytics(campaignId),
  );
  const scope = filteredByAccount ? " Every sending account (this chart has no account filter)." : "";

  if (error) {
    return (
      <div className="card">
        <p className="error-text">{String(error)}</p>
      </div>
    );
  }
  if (!data) {
    return (
      <>
        <ChartCardSkeleton />
        <ChartCardSkeleton />
        <ChartCardSkeleton />
      </>
    );
  }

  const donutData = data.personalized_from.map((s) => ({
    name: SOURCE_LABEL[s.source] || s.source,
    key: s.source,
    value: s.count,
  }));

  return (
    <>
      <div className="card">
        <h3 className="card-title">
          <Icon name="sparkle" size={16} />
          Personalization source
        </h3>
        <p className="card-sub">How each drafted email was written.{scope}</p>
        <ResponsiveContainer width="100%" height={260}>
          <PieChart>
            <Pie data={donutData} dataKey="value" nameKey="name" innerRadius={58} outerRadius={90} paddingAngle={2}>
              {donutData.map((d) => (
                <Cell key={d.key} fill={SOURCE_COLORS[d.key] || "#8e96a8"} />
              ))}
            </Pie>
            <Tooltip contentStyle={tooltipStyle} />
            <Legend wrapperStyle={{ fontSize: 11.5 }} verticalAlign="bottom" />
          </PieChart>
        </ResponsiveContainer>
      </div>

      <div className="card">
        <h3 className="card-title">
          <Icon name="target" size={16} />
          Prospect tier mix
        </h3>
        <p className="card-sub">ICP tier of the prospects being messaged.{scope}</p>
        <ResponsiveContainer width="100%" height={260}>
          <BarChart data={data.tiers} margin={{ top: 16, right: 8, bottom: 4, left: -18 }}>
            <CartesianGrid stroke={GRID} vertical={false} />
            <XAxis dataKey="tier" tickLine={false} axisLine={false} tick={AXIS} tickFormatter={(t) => `Tier ${t}`} />
            <YAxis tickLine={false} axisLine={false} tick={AXIS} allowDecimals={false} />
            <Tooltip contentStyle={tooltipStyle} cursor={{ fill: "rgba(81,69,232,.06)" }} />
            <Bar dataKey="count" name="Prospects" radius={[6, 6, 0, 0]} maxBarSize={64}>
              {data.tiers.map((t) => (
                <Cell key={t.tier} fill={TIER_COLORS[t.tier] || "#8e96a8"} />
              ))}
              <LabelList dataKey="count" position="top" style={{ fill: "#3b4256", fontSize: 12, fontWeight: 600 }} />
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div className="card chart-wide">
        <h3 className="card-title">
          <Icon name="briefcase" size={16} />
          Top industries
        </h3>
        <p className="card-sub">Most represented industries in this scope.{scope}</p>
        <ResponsiveContainer width="100%" height={Math.max(200, data.industries.length * 34 + 24)}>
          <BarChart data={data.industries} layout="vertical" margin={{ top: 4, right: 40, bottom: 4, left: 8 }}>
            <CartesianGrid stroke={GRID} horizontal={false} />
            <XAxis type="number" tickLine={false} axisLine={false} tick={AXIS} allowDecimals={false} />
            <YAxis
              type="category"
              dataKey="industry"
              tickLine={false}
              axisLine={false}
              tick={{ ...AXIS, fontSize: 12, fill: "#3b4256" }}
              width={200}
              interval={0}
            />
            <Tooltip contentStyle={tooltipStyle} cursor={{ fill: "rgba(81,69,232,.06)" }} />
            <Bar dataKey="count" name="Prospects" fill="#5145e8" radius={[0, 5, 5, 0]} maxBarSize={24}>
              <LabelList dataKey="count" position="right" style={{ fill: "#3b4256", fontSize: 12, fontWeight: 600 }} />
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>
    </>
  );
}

function Head({ label }: { label?: string | null }) {
  return (
    <div className="page-head">
      <div className="page-head-text">
        <p className="breadcrumb">Outreach Agent / <span>Analytics</span></p>
        <h1>Analytics</h1>
        <p>Email and campaign performance — by sending account, campaign and booking, with the full pipeline view.</p>
      </div>
      {label && (
        <div className="page-head-actions">
          <span className="run-badge">{label}</span>
        </div>
      )}
    </div>
  );
}
