import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useCachedFetch, invalidate, patchPrefix } from "./hooks/useCachedFetch";
import {
  researchApi,
  type CompanyFilter,
  type Contact,
  type DiscoverRequest,
  type JobSnapshot as ResearchJobSnapshot,
  type RegionOptions,
  type RunSummary,
  type SavedCompany,
  type CompanyDeletePlan,
  type ScoredCompany,
} from "./agents/research";
import { outreachApi, type Campaign } from "./agents/outreach";
import { Nav } from "./components/Nav";
import { CompanyDrawer } from "./components/CompanyDrawer";
import { ConfirmModal } from "./components/ConfirmModal";
import { RunOverlay } from "./components/RunOverlay";
import { ToastStack, type ToastData } from "./components/Toast";
import { RunSelector } from "./components/RunSelector";
import { FailedQualificationsBanner } from "./components/FailedQualificationsBanner";
import { UpcomingMeetingBanner } from "./components/UpcomingMeetingBanner";
import { CampaignSelector } from "./components/CampaignSelector";
import { Home } from "./pages/Home";
import { RunConfig } from "./pages/research/RunConfig";
import { Companies } from "./pages/research/Companies";
import { CompanyDetail } from "./pages/research/CompanyDetail";
import { Contacts } from "./pages/research/Contacts";
import { SavedLists } from "./pages/research/SavedLists";
import { Settings } from "./pages/research/Settings";
import { Analytics } from "./pages/research/Analytics";
import { Prospects } from "./pages/outreach/Prospects";
import { Campaigns } from "./pages/outreach/Campaigns";
import { CampaignDetail } from "./pages/outreach/CampaignDetail";
import { Calendly } from "./pages/outreach/Calendly";
import { Analytics as OutreachAnalytics } from "./pages/outreach/Analytics";
import { Learning as OutreachLearning } from "./pages/outreach/Learning";
import { useRoute } from "./router";
import { getStoredActiveResearchJobId, JobMonitor } from "./jobMonitor";
import { describeDiscoverResult } from "./discoverResult";
import { companyDeleteSummary, companyDeletedText, deleteErrorMessage } from "./deleteCompany";
import { DeleteConfirmModal } from "./components/DeleteConfirmModal";
import { ContinueRun } from "./components/ContinueRun";
import { TopNRefill } from "./components/TopNRefill";
import "./App.css";

type PendingAction = { kind: "qualify" | "contacts"; domains?: string[] };

const JOB_KIND_LABEL: Record<string, string> = {
  discover: "Research run",
  qualify: "Qualification",
  contacts: "Contact discovery",
  advance: "Continuing the run",
};

function App() {
  const [route, navigate] = useRoute();
  const [navCollapsed, setNavCollapsed] = useState(false);
  const [apiStatus, setApiStatus] = useState<Record<string, boolean | null>>({ research: null, outreach: null });

  const [regions, setRegions] = useState<RegionOptions | null>(null);
  // The one run list every page shares (same key): refetched after a job, a rename or a delete invalidates it.
  const { data: runsData, error: runsError } = useCachedFetch<RunSummary[]>("research-runs", () => researchApi.listRuns());
  const runs = useMemo(() => runsData ?? [], [runsData]);

  const { data: campaignsData } = useCachedFetch<Campaign[]>("campaigns", () => outreachApi.listCampaigns());
  const campaigns = campaignsData ?? [];
  const [scopeCampaign, setScopeCampaign] = useState<string | "all">("all");

  const [activeJob, setActiveJob] = useState<ResearchJobSnapshot | null>(null);
  const [cancellingJobId, setCancellingJobId] = useState<string | null>(null);
  // View-only: minimizing the progress card never touches the job monitor below.
  const [runOverlayMinimized, setRunOverlayMinimized] = useState(false);
  const jobMonitorRef = useRef<JobMonitor | null>(null);
  const [scopeRun, setScopeRun] = useState<string | "all">("all");
  const runId = scopeRun === "all" ? "all" : scopeRun;
  const actionRunId = scopeRun === "all" ? (runs[0]?.run_id ?? null) : scopeRun;

  const [companyFilter, setCompanyFilter] = useState<CompanyFilter>({});
  const companiesActive = route.name === "research-companies" || route.name === "research-company";
  const companiesKey = companiesActive && runId ? `companies:${runId}:${JSON.stringify(companyFilter)}` : null;
  const { data: rowsData, loading: rowsLoading } = useCachedFetch<ScoredCompany[]>(
    companiesKey,
    () => researchApi.runCompanies(runId, companyFilter),
  );
  const rows = rowsData ?? [];

  const [selectedDomain, setSelectedDomain] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ScoredCompany | null>(null);
  // What the confirmation shows: the server's own count of what the delete would remove (research + Outreach).
  const [deletePlan, setDeletePlan] = useState<{ domain: string; plan: CompanyDeletePlan | null; error: string | null }>(
    { domain: "", plan: null, error: null });
  const [deleting, setDeleting] = useState(false);
  const [runFormResetKey, setRunFormResetKey] = useState(0);

  const [toasts, setToasts] = useState<ToastData[]>([]);
  const pushToast = useCallback((toast: Omit<ToastData, "id">) => {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    setToasts((cur) => [...cur, { ...toast, id }]);
  }, []);
  const dismissToast = useCallback((id: string) => {
    setToasts((cur) => cur.filter((t) => t.id !== id));
  }, []);

  const [saved, setSaved] = useState<SavedCompany[]>([]);
  const savedDomains = new Set(saved.map((s) => s.domain));
  const [, setSavedLoading] = useState(false);

  const contactsActive = route.name === "research-contacts";
  const { data: contactsData, loading: contactsLoading } = useCachedFetch<Contact[]>(
    contactsActive ? `contacts:${scopeRun}` : null,
    () => researchApi.listContacts(scopeRun),
  );
  const contacts = contactsData ?? [];

  const refreshSaved = useCallback((scope: string | "all") => {
    setSavedLoading(true);
    return researchApi
      .listSaved(scope)
      .then(setSaved)
      .catch(() => {})
      .finally(() => setSavedLoading(false));
  }, []);

  useEffect(() => {
    researchApi.regions().then(setRegions).catch(() => {});
    // Outreach has no lightweight "am I up" route of its own yet -- listing
    // campaigns doubles as the health check, same as Research's listRuns().
    outreachApi
      .listCampaigns()
      .then(() => setApiStatus((s) => ({ ...s, outreach: true })))
      .catch(() => setApiStatus((s) => ({ ...s, outreach: false })));
    refreshSaved("all");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Reading the run list doubles as Research's health check.
  useEffect(() => {
    if (runsError) setApiStatus((s) => ({ ...s, research: false }));
    else if (runsData) setApiStatus((s) => ({ ...s, research: true }));
  }, [runsData, runsError]);

  async function toggleSave(domain: string) {
    const isSaved = savedDomains.has(domain);
    const previous = saved;

    if (isSaved) {
      setSaved((prev) => prev.filter((s) => s.domain !== domain));
    } else {
      const row = rows.find((r) => r.domain === domain);
      setSaved((prev) => [
        {
          domain,
          saved_from_run: actionRunId,
          note: null,
          saved_at: new Date().toISOString(),
          company: null,
          score: row ?? null,
        },
        ...prev,
      ]);
    }

    try {
      if (isSaved) {
        await researchApi.unsave(domain);
      } else {
        await researchApi.save(domain, actionRunId);
      }
    } catch {
      setSaved(previous);
    }
  }

  // A new job starts with the full card again.
  const activeJobId = activeJob?.job_id ?? null;
  useEffect(() => { setRunOverlayMinimized(false); }, [activeJobId]);

  const watchJob = useCallback((jobId: string) => {
    jobMonitorRef.current?.stop();
    const monitor = new JobMonitor(jobId, researchApi, (snap) => {
      setActiveJob(snap);
      if (snap.status === "done" || snap.status === "error" || snap.status === "cancelled" || snap.status === "quota_blocked") {
        setCancellingJobId((current) => current === jobId ? null : current);
        if (snap.run_id && snap.kind === "discover") setScopeRun(snap.run_id);
        // discover/qualify/contacts all change data the cache is holding
        // stale copies of (new/rescored companies, qualification status,
        // new contacts) -- invalidate broadly rather than tracking exactly
        // which company changed.
        invalidate("companies");
        invalidate("company-detail");
        invalidate("contacts");
        invalidate("analytics");
        invalidate("research-runs");
        for (const key of ["advance-plan", "refill-plan", "prospects", "campaigns", "campaign-items"]) invalidate(key);

        const label = JOB_KIND_LABEL[snap.kind] || snap.kind;
        if (snap.status === "error") {
          const message = snap.error || "Failed for an unknown reason.";
          setRunError(message);
          pushToast({ tone: "error", title: `${label} failed`, message });
        } else if (snap.status === "cancelled") {
          setRunError(null);
          pushToast({ tone: "success", title: `${label} cancelled`, message: "Progress and results saved before cancellation remain available." });
        } else if (snap.status === "quota_blocked") {
          const message = snap.error || "Gemini quota is exhausted. The job remains saved and can be resumed after quota recovery.";
          setRunError(message);
          pushToast({ tone: "error", title: `${label} paused by Gemini quota`, message });
        } else if (snap.kind === "discover") {
          const { tone, message } = describeDiscoverResult(snap.result);
          setRunError(null);
          pushToast({ tone, title: tone === "success" ? `${label} completed` : `${label} completed with issues`, message });
          if (tone === "success") setRunFormResetKey((k) => k + 1);
        } else {
          pushToast({ tone: "success", title: `${label} completed` });
        }

        if (snap.status !== "quota_blocked") {
          setTimeout(() => {
            setActiveJob((current) => (current?.job_id === jobId ? null : current));
          }, 5000);
        }
      }
    }, window.localStorage);
    jobMonitorRef.current = monitor;
    monitor.start();
  }, [pushToast]);

  useEffect(() => {
    const jobId = getStoredActiveResearchJobId(window.localStorage);
    console.info("research:startup:restore", { jobId, hasStoredJob: !!jobId });
    if (jobId) {
      setActiveJob({
        job_id: jobId,
        kind: "discover",
        run_id: null,
        status: "pending",
        done: 0,
        total: 0,
        current_domain: null,
        result: null,
        error: null,
      });
      watchJob(jobId);
    }
    return () => jobMonitorRef.current?.stop();
  }, [watchJob]);

  async function handleDiscover(req: DiscoverRequest) {
    setRunError(null);
    try {
      const { job_id } = await researchApi.startDiscover(req);
      console.info("research:startup:new-discover", { jobId: job_id, region: req.region, limit: req.limit, autoQualifyTop: req.auto_qualify_top, autoQualifyTiers: req.auto_qualify_tiers });
      setActiveJob({
        job_id,
        kind: "discover",
        run_id: null,
        status: "pending",
        done: 0,
        total: req.limit ?? 100,
        current_domain: null,
        result: null,
        error: null,
      });
      navigate({ name: "research-runs" });
      watchJob(job_id);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setRunError(message);
      pushToast({ tone: "error", title: "Couldn't start research run", message });
    }
  }

  async function handleCancelResearch() {
    const jobId = activeJob?.job_id;
    if (!jobId || activeJob?.kind !== "discover" || cancellingJobId === jobId) return;
    setCancellingJobId(jobId);
    try {
      await researchApi.cancelJob(jobId);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setCancellingJobId(null);
      pushToast({ tone: "error", title: "Couldn't cancel research", message });
    }
  }

  function handleResumeRun(jobId: string, runId: string) {
    setActiveJob({
      job_id: jobId,
      kind: "discover",
      run_id: runId,
      status: "pending",
      done: 0,
      total: 1,
      current_domain: null,
      result: null,
      error: null,
    });
    navigate({ name: "research-runs" });
    watchJob(jobId);
  }

  async function handleSuppress(domain: string) {
    if (!actionRunId) return;
    setSelectedDomain(null);
    navigate({ name: "research-companies" });
    patchPrefix<ScoredCompany[]>("companies", (cur) => cur.filter((c) => c.domain !== domain));
    try {
      await researchApi.suppress(actionRunId, domain, "suppressed via UI");
    } catch {
      invalidate("companies");
    }
  }

  function openDeleteCompany(row: ScoredCompany) {
    setDeleteTarget(row);
    setDeletePlan({ domain: row.domain, plan: null, error: null });
    researchApi.companyDeletePlan(row.domain).then(
      (plan) => setDeletePlan((cur) => (cur.domain === row.domain ? { domain: row.domain, plan, error: null } : cur)),
      (e) => setDeletePlan((cur) => (cur.domain === row.domain
        ? { domain: row.domain, plan: null, error: deleteErrorMessage(e) } : cur)),
    );
  }

  // Not optimistic: the delete is permanent and can be refused, so the row only
  // leaves the screen once the server says it is gone. The server removes the company's Outreach
  // prospect, campaign items and drafts too, so every Outreach list is refreshed as well.
  async function confirmDeleteCompany() {
    const target = deleteTarget;
    if (!target || deleting) return;
    const engaged = deletePlan.plan?.outreach.status === "ok" && deletePlan.plan.outreach.engaged_items > 0;
    setDeleting(true);
    try {
      const result = await researchApi.deleteCompany(target.domain, { confirmEngaged: engaged });
      const { domain } = result;
      setDeleteTarget(null);
      setSelectedDomain((current) => (current === target.domain ? null : current));
      setSaved((prev) => prev.filter((s) => s.domain !== domain));
      patchPrefix<ScoredCompany[]>("companies", (cur) => cur.filter((c) => c.domain !== domain));
      for (const key of ["companies", "company-detail", "contacts", "qualify-failed", "research-analytics", "analytics",
        "suppression", "prospects", "campaigns", "campaign-items", "outreach-analytics", "bookings", "refill-plan"]) {
        invalidate(key);
      }
      pushToast({ tone: "success", title: `${target.name || domain} deleted`, message: companyDeletedText(result) });
    } catch (e) {
      // Stay open with the reason: a refusal or an unreachable Outreach means nothing was deleted.
      setDeletePlan((cur) => ({ ...cur, error: deleteErrorMessage(e) }));
    } finally {
      setDeleting(false);
    }
  }

  async function confirmPendingAction() {
    if (!pendingAction || !actionRunId) return;
    const tiers = pendingAction.domains ? ["A", "B", "C", "D"] : null;   // null: the run's own tiers
    const kind = pendingAction.kind;
    setPendingAction(null);

    try {
      // A single-domain action (e.g. CompanyDetail's "Qualify with AI") must
      // be scoped to just that domain and forced -- without `domains`, this
      // used to broaden to every pending company across all four tiers
      // (tiers was widened to A-D above but the domain restriction was never
      // actually sent), so clicking "qualify" for one company silently
      // re-qualified the whole run instead. `force: true` ensures a person
      // re-qualifying one already-qualified company (e.g. after editing the
      // prompt, or retrying a stale result) isn't silently skipped by the
      // already-qualified check.
      const resp = kind === "qualify"
        ? await researchApi.startQualify(actionRunId, tiers, !!pendingAction.domains, pendingAction.domains)
        : await researchApi.startContacts(actionRunId, tiers, false, pendingAction.domains);
      if (!resp.job_id) {
        pushToast({ tone: "success", title: resp.message || "Nothing to do" });
        return;
      }
      setActiveJob({
        job_id: resp.job_id,
        kind,
        run_id: actionRunId,
        status: "pending",
        done: 0,
        total: resp.companies || 0,
        current_domain: null,
        result: null,
        error: null,
      });
      watchJob(resp.job_id);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      pushToast({ tone: "error", title: `Couldn't start ${JOB_KIND_LABEL[kind] || kind}`, message });
    }
  }

  const busy = activeJob?.status === "running" || activeJob?.status === "pending";
  const showResearchSelector =
    route.name.startsWith("research-") && route.name !== "research-runs" && route.name !== "research-company";
  const showCampaignSelector = route.name === "outreach-analytics";

  return (
    <div className={`shell${navCollapsed ? " shell--collapsed" : ""}`}>
      <Nav
        currentRoute={route}
        onNavigate={navigate}
        collapsed={navCollapsed}
        onToggle={() => setNavCollapsed((v) => !v)}
        apiStatus={apiStatus}
      />

      <main className="main">
        <UpcomingMeetingBanner onOpen={() => navigate({ name: "outreach-calendly", tab: "bookings" })} />
        {showResearchSelector && <RunSelector runs={runs} value={scopeRun} onChange={setScopeRun} />}
        {showCampaignSelector && <CampaignSelector campaigns={campaigns} value={scopeCampaign} onChange={setScopeCampaign} />}

        {route.name === "home" && <Home onNavigate={navigate} />}

        {route.name === "research-company" && (
          runs.length > 0 ? (
            <CompanyDetail
              runId={runId}
              domain={route.domain}
              busy={busy}
              onBack={() => navigate({ name: "research-companies" })}
              onQualify={(d) => setPendingAction({ kind: "qualify", domains: [d] })}
              onContacts={(d) => setPendingAction({ kind: "contacts", domains: [d] })}
              onSuppress={handleSuppress}
            />
          ) : (
            <p className="hint">Loading…</p>
          )
        )}

        {route.name === "research-runs" && (
          <RunConfig
            regions={regions}
            onDiscover={handleDiscover}
            onCancel={handleCancelResearch}
            onResume={(jobId) => {
              researchApi.resumeJob(jobId).then((snapshot) => watchJob(snapshot.job_id)).catch((error) => {
                pushToast({ tone: "error", title: "Could not resume research", message: error instanceof Error ? error.message : String(error) });
              });
            }}
            cancelling={cancellingJobId === activeJob?.job_id}
            activeJob={activeJob}
            error={runError}
            resetKey={runFormResetKey}
          />
        )}

        {route.name === "research-companies" && (
          <>
            <FailedQualificationsBanner
              runId={actionRunId}
              onRetryStarted={(jobId, total) => {
                setActiveJob({
                  job_id: jobId, kind: "qualify", run_id: actionRunId,
                  status: "pending", done: 0, total, current_domain: null,
                  result: null, error: null,
                });
                watchJob(jobId);
              }}
            />
            <ContinueRun
              runId={actionRunId}
              onStarted={(jobId, total) => {
                setActiveJob({
                  job_id: jobId, kind: "advance", run_id: actionRunId,
                  status: "pending", done: 0, total, current_domain: null,
                  result: null, error: null,
                });
                watchJob(jobId);
              }}
            />
            <TopNRefill
              runId={actionRunId}
              onSearchStarted={(jobId, total) => {
                setActiveJob({
                  job_id: jobId, kind: "contacts", run_id: actionRunId,
                  status: "pending", done: 0, total, current_domain: null,
                  result: null, error: null,
                });
                watchJob(jobId);
              }}
              onDone={(message) => pushToast({ tone: "success", title: "Top N updated", message })}
            />
            <Companies
              rows={rows}
              loading={rowsLoading}
              hasRun={runs.length > 0}
              filter={companyFilter}
              selectedDomain={selectedDomain}
              savedDomains={savedDomains}
              onFilterChange={setCompanyFilter}
              onSelect={setSelectedDomain}
              onToggleSave={toggleSave}
              onDelete={openDeleteCompany}
              onNewRun={() => navigate({ name: "research-runs" })}
            />
          </>
        )}

        {route.name === "research-analytics" && <Analytics runId={scopeRun} runs={runs} />}

        {route.name === "research-saved" && (
          <SavedLists
            saved={saved}
            loading={false}
            onUnsave={toggleSave}
            onOpen={(d) => navigate({ name: "research-company", domain: d })}
            onBrowse={() => navigate({ name: "research-companies" })}
          />
        )}

        {route.name === "research-contacts" && (
          <Contacts
            contacts={contacts}
            loading={contactsLoading}
            onOpenCompany={(d) => navigate({ name: "research-company", domain: d })}
          />
        )}

        {route.name === "research-settings" && (
          <Settings onRunDeleted={() => refreshSaved(scopeRun)} onRunResumed={handleResumeRun} />
        )}

        {route.name === "outreach-prospects" && <Prospects />}

        {route.name === "outreach-campaigns" && (
          <Campaigns onOpenCampaign={(id, campaignName) => navigate({ name: "outreach-campaign", campaignId: id, campaignName })} />
        )}

        {route.name === "outreach-campaign" && (
          <CampaignDetail
            campaignId={route.campaignId}
            campaignName={route.campaignName}
            onBack={() => navigate({ name: "outreach-campaigns" })}
          />
        )}

        {route.name === "outreach-calendly" && (
          <Calendly
            activeTab={route.tab === "event-types" ? "event-types" : "bookings"}
            onTabChange={(tab) => navigate({ name: "outreach-calendly", tab })}
            onOpenCampaign={(id, campaignName) => navigate({ name: "outreach-campaign", campaignId: id, campaignName })}
          />
        )}

        {route.name === "outreach-analytics" && (
          <OutreachAnalytics campaignId={scopeCampaign} campaigns={campaigns} onCampaignChange={setScopeCampaign} />
        )}

        {route.name === "outreach-learning" && <OutreachLearning />}
      </main>

      {selectedDomain && runs.length > 0 && route.name !== "research-company" && (
        <CompanyDrawer
          runId={runId}
          domain={selectedDomain}
          onClose={() => setSelectedDomain(null)}
          onOpenFull={() => {
            navigate({ name: "research-company", domain: selectedDomain });
            setSelectedDomain(null);
          }}
        />
      )}

      {pendingAction && (
        <ConfirmModal
          title={pendingAction.kind === "qualify" ? "Run LLM qualification?" : "Run contact discovery?"}
          message={
            pendingAction.kind === "qualify"
              ? "This spends LLM API tokens/quota (Gemini or Anthropic, whichever is configured)."
              : "This spends Hunter.io search quota (25/month on the free tier)."
          }
          onConfirm={confirmPendingAction}
          onCancel={() => setPendingAction(null)}
        />
      )}

      {deleteTarget && (
        <DeleteConfirmModal
          title="Delete company?"
          summary={companyDeleteSummary(deleteTarget.name || "", deleteTarget.domain,
            deletePlan.domain === deleteTarget.domain ? deletePlan.plan : null)}
          error={deletePlan.domain === deleteTarget.domain ? deletePlan.error : null}
          busy={deleting}
          confirmLabel="Delete company"
          onConfirm={confirmDeleteCompany}
          onCancel={() => setDeleteTarget(null)}
        />
      )}

      {activeJob && (
        activeJob.status === "running" || activeJob.status === "pending"
        // Minimized, the bar stays to show how the job ended (the full card has always just closed).
        || (runOverlayMinimized && ["done", "error", "cancelled", "quota_blocked"].includes(activeJob.status))
      ) && (
        <RunOverlay
          job={activeJob}
          minimized={runOverlayMinimized}
          onToggleMinimized={() => setRunOverlayMinimized((m) => !m)}
          onResume={() => {
            researchApi.resumeJob(activeJob.job_id).then((snapshot) => watchJob(snapshot.job_id)).catch((error) => {
              pushToast({ tone: "error", title: "Could not resume research", message: error instanceof Error ? error.message : String(error) });
            });
          }}
        />
      )}

      <ToastStack toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}

export default App;
