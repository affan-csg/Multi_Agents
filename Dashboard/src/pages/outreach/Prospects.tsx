import { useCallback, useEffect, useMemo, useState } from "react";
import { useCachedFetch } from "../../hooks/useCachedFetch";
import type { SortingState } from "@tanstack/react-table";
import { researchApi, type RunSummary } from "../../agents/research";
import {
  outreachApi, type Campaign, type ImportedProspect, type ImportJobResult, type JobSnapshot, type ProspectDeletePlan,
} from "../../agents/outreach";
import { CACHE_ONLY, NO_CAMPAIGN_CHOSEN, canStartImport, importCampaignId, importSummary } from "../../addProspects";
import { EmptyState, Icon, StatCard } from "../../components/ui";
import { ProspectsTable } from "../../components/ProspectsTable";
import { RunOverlay } from "../../components/RunOverlay";
import { ConfirmModal } from "../../components/ConfirmModal";
import { DeleteConfirmModal } from "../../components/DeleteConfirmModal";
import { ContactManagerModal } from "../../components/ContactManagerModal";
import { deleteErrorMessage, prospectDeleteSummary, prospectDeletedText } from "../../deleteCompany";
import { invalidate } from "../../hooks/useCachedFetch";
import {
  AssessmentFilterControls,
} from "../../components/ResearchAssessmentFilters";
import {
  EMPTY_ASSESSMENT_FILTERS,
  matchesAssessmentFilters,
  type AssessmentFilters,
} from "../../components/assessmentFilterLogic";

const TIER_OPTIONS = ["A", "B", "C", "D"] as const;
const CONTACT_OPTIONS = [
  { value: "with-contact", label: "With contact" },
  { value: "qualified", label: "LLM-qualified" },
  { value: "qualification-failed", label: "Qualification failed" },
] as const;
type ContactFilter = (typeof CONTACT_OPTIONS)[number]["value"] | "all";

export function Prospects() {
  const { data: runsData } = useCachedFetch<RunSummary[]>("research-runs", () => researchApi.listRuns());
  const runs = runsData ?? [];
  const runLabels = useMemo(() => new Map(runs.map((r) => [r.run_id, r.label || r.run_id])), [runs]);
  const [deleteTarget, setDeleteTarget] = useState<ImportedProspect | null>(null);
  // The company whose contact manager is open: the default shown in the table follows what is chosen there.
  const [contactsFor, setContactsFor] = useState<ImportedProspect | null>(null);
  const [deletePlan, setDeletePlan] = useState<{ domain: string; plan: ProspectDeletePlan | null; error: string | null }>(
    { domain: "", plan: null, error: null });
  const [deletingProspect, setDeletingProspect] = useState(false);
  const [prospectDeleteResult, setProspectDeleteResult] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<string>("");
  const [tiers, setTiers] = useState("A,B,C");
  const [sorting, setSorting] = useState<SortingState>([{ id: "score", desc: true }]);
  const [activeJob, setActiveJob] = useState<JobSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [importResult, setImportResult] = useState<{ tone: "success" | "warning" | "neutral"; lines: string[] } | null>(null);
  // Where the imported companies go. Never defaulted: a person says "this campaign" or "just cache them".
  const [campaignChoice, setCampaignChoice] = useState<string>(NO_CAMPAIGN_CHOSEN);
  const { data: campaignsData } = useCachedFetch<Campaign[]>("campaigns", () => outreachApi.listCampaigns());
  // The synthetic Test Campaign only holds its own fixtures; real prospects are never added to it.
  const campaigns = (campaignsData ?? []).filter((c) => !c.selection?.test);

  const [tierFilter, setTierFilter] = useState<Set<string>>(new Set());
  const [contactFilter, setContactFilter] = useState<ContactFilter>("all");
  const [assessmentFilters, setAssessmentFilters] = useState<AssessmentFilters>(EMPTY_ASSESSMENT_FILTERS);
  const [search, setSearch] = useState("");
  // "" = view prospects from every research run pooled together (the
  // previous, only, behavior); any other value scopes the table to just
  // that run -- independent from `selectedRun` above, which only drives
  // the Import card and would otherwise force filtering to whatever run
  // someone last picked to import from.
  const [viewRun, setViewRun] = useState<string>("");
  const [confirmDeleteRun, setConfirmDeleteRun] = useState(false);
  const [deletingRun, setDeletingRun] = useState(false);
  const [deleteRunError, setDeleteRunError] = useState<string | null>(null);
  const [deleteRunResult, setDeleteRunResult] = useState<string | null>(null);

  const { data: prospectsData, loading, refresh: refreshProspects } = useCachedFetch<ImportedProspect[]>(
    viewRun ? `prospects:${viewRun}` : "prospects:all",
    () => outreachApi.listProspects(viewRun || undefined),
  );
  const allProspects = prospectsData ?? [];

  const prospects = useMemo(() => {
    let rows = allProspects;
    if (tierFilter.size > 0) rows = rows.filter((p) => p.tier && tierFilter.has(p.tier));
    if (contactFilter === "with-contact") rows = rows.filter((p) => p.contact_email);
    if (contactFilter === "qualified") rows = rows.filter((p) => p.pain_summary);
    if (contactFilter === "qualification-failed") rows = rows.filter((p) => p.qualification_failed);
    rows = rows.filter((p) => matchesAssessmentFilters(p.raw_prospect?.research_assessment, assessmentFilters));
    if (search.trim()) {
      const needle = search.toLowerCase();
      rows = rows.filter(
        (p) =>
          (p.name || p.research_domain).toLowerCase().includes(needle) ||
          p.research_domain.toLowerCase().includes(needle) ||
          (p.industry || "").toLowerCase().includes(needle),
      );
    }
    return rows;
  }, [allProspects, tierFilter, contactFilter, assessmentFilters, search]);

  function toggleTier(tier: string) {
    setTierFilter((prev) => {
      const next = new Set(prev);
      if (next.has(tier)) next.delete(tier);
      else next.add(tier);
      return next;
    });
  }

  const hasActiveFilters = tierFilter.size > 0 || contactFilter !== "all" || Object.values(assessmentFilters).some(Boolean) || search.trim() !== "" || viewRun !== "";

  function clearFilters() {
    setTierFilter(new Set());
    setContactFilter("all");
    setAssessmentFilters(EMPTY_ASSESSMENT_FILTERS);
    setSearch("");
    setViewRun("");
  }

  useEffect(() => {
    if (runs.length > 0 && !selectedRun) setSelectedRun(runs[0].run_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runs]);

  const stats = useMemo(() => ({
    total: allProspects.length,
    withContact: allProspects.filter((p) => p.contact_email).length,
    qualified: allProspects.filter((p) => p.pain_summary).length,
    qualificationFailed: allProspects.filter((p) => p.qualification_failed).length,
    tierA: allProspects.filter((p) => p.tier === "A").length,
  }), [allProspects]);

  async function handleImport() {
    if (!canStartImport(selectedRun, campaignChoice)) return;
    setError(null);
    setImportResult(null);
    const selectedTiers = tiers.split(",").map((t) => t.trim().toUpperCase()).filter(Boolean);
    const runLabel = runs.find((r) => r.run_id === selectedRun)?.label || selectedRun;
    try {
      const campaignId = importCampaignId(campaignChoice);
      const { job_id } = await outreachApi.startImport({ run_id: selectedRun, tiers: selectedTiers, campaign_id: campaignId });
      setActiveJob({
        job_id, kind: "import", campaign_id: null, status: "pending",
        done: 0, total: 0, current_domain: null, result: null, error: null,
      });
      const ws = outreachApi.jobSocket(job_id, (snap) => {
        setActiveJob(snap);
        if (snap.status === "done" || snap.status === "error") {
          ws.close();
          refreshProspects();
          if (snap.status === "error") {
            setError(snap.error || "Import failed for an unknown reason.");
          } else {
            const result = snap.result as ImportJobResult | null;
            const summary = importSummary(runLabel, result);
            if ((result?.imported ?? 0) === 0) {
              summary.lines.push(
                `Either no companies in this run scored in tier(s) ${selectedTiers.join(", ") || "(none)"}, or none of the matching ` +
                "companies were selected for Outreach by the run's Top N (a missing contact email does not matter).");
            }
            setImportResult(summary);
            if (result?.campaign) {
              // Cards now exist: every list that shows them is refreshed.
              for (const key of ["campaigns", "campaign-items", "outreach-analytics"]) invalidate(key);
            }
          }
          setTimeout(() => setActiveJob((cur) => (cur?.job_id === job_id ? null : cur)), 4000);
        }
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleDeleteRunProspects() {
    if (!viewRun) return;
    setConfirmDeleteRun(false);
    setDeletingRun(true);
    setDeleteRunError(null);
    setDeleteRunResult(null);
    const runLabel = runs.find((r) => r.run_id === viewRun)?.label || viewRun;
    try {
      const result = await outreachApi.deleteProspectsByRun(viewRun);
      invalidate("prospects");
      invalidate("campaigns");
      invalidate("campaign-items");
      invalidate("outreach-analytics");
      setDeleteRunResult(
        `Removed ${result.prospects_removed} prospect${result.prospects_removed === 1 ? "" : "s"}`
          + (result.campaigns_removed > 0
            ? ` and ${result.campaigns_removed} campaign${result.campaigns_removed === 1 ? "" : "s"} built from "${runLabel}".`
            : ` from "${runLabel}".`),
      );
      setViewRun("");
    } catch (e) {
      setDeleteRunError(e instanceof Error ? e.message : String(e));
    } finally {
      setDeletingRun(false);
    }
  }

  const openDelete = useCallback((row: ImportedProspect) => {
    const domain = row.research_domain;
    setDeleteTarget(row);
    setProspectDeleteResult(null);
    setDeletePlan({ domain, plan: null, error: null });
    outreachApi.prospectDeletePlan(domain).then(
      (plan) => setDeletePlan((cur) => (cur.domain === domain ? { domain, plan, error: null } : cur)),
      (e) => setDeletePlan((cur) => (cur.domain === domain ? { domain, plan: null, error: deleteErrorMessage(e) } : cur)),
    );
  }, []);

  // Not optimistic: the row leaves only once the server says it is gone. The delete also removes the
  // prospect's campaign items and drafts, so every list that shows them is refreshed.
  async function confirmDeleteProspect() {
    const target = deleteTarget;
    if (!target || deletingProspect) return;
    const engaged = (deletePlan.plan?.engaged_items ?? 0) > 0;
    setDeletingProspect(true);
    try {
      const result = await outreachApi.deleteProspect(target.research_domain, { acknowledgeEngaged: engaged });
      setDeleteTarget(null);
      for (const key of ["prospects", "campaigns", "campaign-items", "outreach-analytics", "bookings"]) invalidate(key);
      refreshProspects();
      setProspectDeleteResult(`${target.name || target.research_domain} deleted. ${prospectDeletedText(result)}`);
    } catch (e) {
      setDeletePlan((cur) => ({ ...cur, error: deleteErrorMessage(e) }));
    } finally {
      setDeletingProspect(false);
    }
  }

  const busy = activeJob?.status === "running" || activeJob?.status === "pending";

  return (
    <>
      <div className="page-head">
        <div className="page-head-text">
          <p className="breadcrumb">Outreach Agent / <span>Prospects</span></p>
          <h1>Prospects</h1>
          <p>Qualified companies imported from the Research Agent, cached locally for outreach.</p>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 20 }}>
        <h3 className="card-title">Import from a research run</h3>
        <p className="card-sub">
          Pulls scored companies from the Research Agent's API — never touches its database directly.
        </p>
        <div className="field-row">
          <div className="field-group">
            <label>Research run</label>
            <select
              value={selectedRun}
              onChange={(e) => {
                setSelectedRun(e.target.value);
                setImportResult(null);
                setError(null);
              }}
            >
              {runs.length === 0 && <option value="">No runs found</option>}
              {runs.map((r) => (
                <option key={r.run_id} value={r.run_id}>
                  {r.label || r.run_id}
                </option>
              ))}
            </select>
          </div>
          <div className="field-group">
            <label>Tiers to import</label>
            <input value={tiers} onChange={(e) => setTiers(e.target.value)} placeholder="A,B,C" />
          </div>
          <div className="field-group">
            <label>Add to campaign</label>
            <select
              value={campaignChoice}
              onChange={(e) => { setCampaignChoice(e.target.value); setImportResult(null); setError(null); }}
              aria-label="Campaign for the imported prospects"
            >
              <option value={NO_CAMPAIGN_CHOSEN}>Choose where these go…</option>
              <option value={CACHE_ONLY}>Import only — add them to a campaign later</option>
              {campaigns.map((c) => (
                <option key={c.campaign_id} value={c.campaign_id}>{c.name || c.campaign_id}</option>
              ))}
            </select>
          </div>
        </div>
        <p className="hint">
          {campaignChoice === NO_CAMPAIGN_CHOSEN && "Choose a campaign, or import only. Nothing is assigned to a campaign by default."}
          {campaignChoice === CACHE_ONLY && "The companies are cached here only. Open a campaign and use “Add prospects” to put them in."}
          {campaignChoice !== NO_CAMPAIGN_CHOSEN && campaignChoice !== CACHE_ONLY &&
            "Every eligible company becomes a card in this campaign's Manual Review. Nothing is approved or sent; a company that already has a card there is left as it is."}
        </p>
        {error && <p className="error-text">{error}</p>}
        {!error && importResult && (
          <div role="status">
            {importResult.lines.map((line) => (
              <p key={line} className={importResult.tone === "success" ? "success-text" : "warning-text"}>{line}</p>
            ))}
          </div>
        )}
        <button type="button" className="primary" onClick={handleImport} disabled={busy || !canStartImport(selectedRun, campaignChoice)}>
          <Icon name="refresh" size={15} />
          {busy ? "Importing…" : campaignChoice === CACHE_ONLY || campaignChoice === NO_CAMPAIGN_CHOSEN
            ? "Import qualified prospects" : "Import and add to campaign"}
        </button>
      </div>

      <div className="stat-grid stat-grid--compact">
        <StatCard compact icon="target" tone="accent" value={stats.total.toLocaleString()} label="Cached prospects" />
        <StatCard compact icon="mail" tone="mint" value={stats.withContact.toLocaleString()} label="With contact email" />
        <StatCard compact icon="sparkle" tone="violet" value={stats.qualified.toLocaleString()} label="LLM-qualified" />
        <StatCard compact icon="star" tone="amber" value={stats.tierA.toLocaleString()} label="Tier A" />
        {stats.qualificationFailed > 0 && (
          <StatCard
            compact
            icon="info"
            tone="amber"
            value={stats.qualificationFailed.toLocaleString()}
            label="Qualification failed"
          />
        )}
      </div>

      <div className="filter-bar">
        <div className="filter-bar-row">
          <Icon name="filter" size={14} />
          <select
            value={viewRun}
            onChange={(e) => setViewRun(e.target.value)}
            style={{ maxWidth: 220 }}
            aria-label="Filter prospects by research run"
          >
            <option value="">All research runs</option>
            {runs.map((r) => (
              <option key={r.run_id} value={r.run_id}>
                {r.label || r.run_id}
              </option>
            ))}
          </select>
          {viewRun && (
            <button
              type="button"
              className="danger"
              onClick={() => setConfirmDeleteRun(true)}
              disabled={deletingRun}
              title="Delete every prospect (and campaign built from them) imported from this research run"
            >
              <Icon name="trash" size={13} />
              {deletingRun ? "Removing…" : "Delete this run's prospects"}
            </button>
          )}
          <span className="filter-bar-divider" />
          <div className="chip-row">
            {TIER_OPTIONS.map((t) => (
              <button
                key={t}
                type="button"
                className={`chip${tierFilter.has(t) ? " chip-active" : ""}`}
                onClick={() => toggleTier(t)}
              >
                Tier {t}
              </button>
            ))}
            <span className="filter-bar-divider" />
            {CONTACT_OPTIONS.map((o) => (
              <button
                key={o.value}
                type="button"
                className={`chip${contactFilter === o.value ? " chip-active" : ""}`}
                onClick={() => setContactFilter((cur) => (cur === o.value ? "all" : o.value))}
              >
                {o.label}
              </button>
            ))}
          </div>
          {hasActiveFilters && (
            <button type="button" className="filter-bar-clear" onClick={clearFilters}>
              <Icon name="close" size={12} />
              Clear filters
            </button>
          )}
        </div>
        <AssessmentFilterControls filters={assessmentFilters} onChange={setAssessmentFilters} />
        <div className="search-wrap">
          <Icon name="search" size={16} />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search company, domain, industry…"
          />
          {search && (
            <button type="button" className="search-wrap-clear" aria-label="Clear search" onClick={() => setSearch("")}>
              <Icon name="close" size={13} />
            </button>
          )}
        </div>
      </div>

      {deleteRunError && <p className="error-text">{deleteRunError}</p>}
      {deleteRunResult && <p className="success-text">{deleteRunResult}</p>}
      {prospectDeleteResult && <p className="success-text" role="status">{prospectDeleteResult}</p>}

      <div className="table-card">
        {!loading && allProspects.length === 0 ? (
          <EmptyState icon="target" message="No prospects imported yet — import from a research run above." />
        ) : !loading && prospects.length === 0 ? (
          <EmptyState icon="search" message="No prospects match your filters." />
        ) : (
          <ProspectsTable
            prospects={prospects}
            loading={loading}
            runLabels={runLabels}
            sorting={sorting}
            onSortingChange={setSorting}
            onDelete={openDelete}
            onContacts={setContactsFor}
          />
        )}
      </div>

      {activeJob && busy && <RunOverlay job={activeJob} />}

      {contactsFor && (
        <ContactManagerModal
          domain={contactsFor.research_domain}
          companyName={contactsFor.name || contactsFor.research_domain}
          onClose={() => setContactsFor(null)}
          onContactsChanged={() => { invalidate("prospects"); invalidate("campaign-items"); }}
        />
      )}

      {deleteTarget && (
        <DeleteConfirmModal
          title="Delete prospect?"
          summary={prospectDeleteSummary(deleteTarget.name || "", deleteTarget.research_domain,
            deletePlan.domain === deleteTarget.research_domain ? deletePlan.plan : null)}
          error={deletePlan.domain === deleteTarget.research_domain ? deletePlan.error : null}
          busy={deletingProspect}
          confirmLabel="Delete prospect"
          onConfirm={confirmDeleteProspect}
          onCancel={() => setDeleteTarget(null)}
        />
      )}

      {confirmDeleteRun && viewRun && (
        <ConfirmModal
          title="Delete this run's prospects?"
          message={
            `Removes every prospect imported from "${runs.find((r) => r.run_id === viewRun)?.label || viewRun}" `
            + "from this cache, along with any campaign (and its items) built from them. The research run itself "
            + "and its data in the Research Agent are not affected. This cannot be undone."
          }
          danger
          confirmLabel="Delete prospects"
          onConfirm={handleDeleteRunProspects}
          onCancel={() => setConfirmDeleteRun(false)}
        />
      )}
    </>
  );
}
