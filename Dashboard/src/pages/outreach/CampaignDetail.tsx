import { useEffect, useRef, useState, type CSSProperties } from "react";
import {
  AGENT_OWNED_STAGES,
  MANUAL_STAGES,
  outreachApi,
  STAGE_ORDER,
  type AutomationStatus,
  type Campaign,
  type ConversationSettings,
  type ImportedProspect,
  type ItemConversation,
  type JobSnapshot,
  type MessagePreview,
  type OutreachItem,
  type PositioningStatus,
  type ManualContactResult,
  type RecipientChangeResult,
  type ReplyIntent,
  type Stage,
  type TickResult,
} from "../../agents/outreach";
import { Avatar, EmptyState, Icon, ScorePill, type IconName } from "../../components/ui";
import { RunOverlay } from "../../components/RunOverlay";
import { useCachedFetch, invalidate, patch } from "../../hooks/useCachedFetch";
import {
  HOLD_EXPLANATION, HOLD_LABEL, bulkRedraftSummary, describeSendResult, holdExplanation, holdSummary, keptDraftNotice,
  pendingNote, sendBlockSummary,
} from "../../recipientHold";
import {
  QUALITY_FOOTNOTE, isUnchecked, qualityChip, qualityLines, qualitySummary, reviseNotice, uncheckedSummary,
} from "../../draftQuality";
import { AddProspectsModal } from "../../components/AddProspectsModal";
import { addSummary } from "../../addProspects";
import { ConfirmModal } from "../../components/ConfirmModal";
import { ChangeRecipientModal } from "../../components/ChangeRecipientModal";
import { AddContactModal } from "../../components/AddContactModal";
import { ContactManagerModal } from "../../components/ContactManagerModal";
import { needsContact } from "../../manualContact";
import { verificationLabel } from "../../components/RecipientContacts";
import { cardPatch, editOutcomeText, isError as editNeedsWork, redraftPatch } from "../../draftEdit";
import { routeToPath } from "../../router";
import { UNCONFIRMED_JOBS_HINT } from "../../jobDiscovery";
import { senderWarning, toLocalInput } from "./scheduledSend";

/** UTC ISO timestamp -> short local-time string, "never" when absent. The
 *  server stores and compares everything in UTC; this is display only. */
function fmtUtc(iso: string | null | undefined): string {
  if (!iso) return "never";
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  if (Number.isNaN(d.getTime())) return "unknown";
  return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const STAGE_LABEL: Record<Stage, string> = {
  needs_review: "Needs Review",
  pending: "Pending",
  sent: "Sent",
  waiting: "No Reply / Waiting",
  replied: "Replied",
  booked: "Booked",
  not_interested: "Failed",
  bounced: "Bounced",
  failed: "Send Failed",
};

const STAGE_STAT_LABEL: Record<Stage, string> = {
  needs_review: "Needs Review",
  pending: "Pending",
  sent: "Sent",
  waiting: "Waiting",
  replied: "Replied",
  booked: "Booked",
  not_interested: "Failed",
  bounced: "Bounced",
  failed: "Send Failed",
};

const STAGE_SUBLABEL: Record<Stage, string> = {
  needs_review: "Held for a person, not send-ready",
  pending: "Ready to send",
  sent: "Delivered",
  waiting: "Follow-up due",
  replied: "Needs attention",
  booked: "Meetings",
  not_interested: "Rejected, no further outreach",
  bounced: "Undeliverable, no follow-up",
  failed: "Send failed",
};

const STAGE_ICON: Record<Stage, IconName> = {
  needs_review: "info",
  pending: "send",
  sent: "check",
  waiting: "clock",
  replied: "mail",
  booked: "calendar",
  not_interested: "close",
  bounced: "close",
  failed: "close",
};

const STAGE_TONE: Record<Stage, "accent" | "mint" | "amber" | "violet"> = {
  needs_review: "amber",
  pending: "accent",
  sent: "mint",
  waiting: "amber",
  replied: "mint",
  booked: "violet",
  not_interested: "amber",
  bounced: "amber",
  failed: "amber",
};

const STAGE_EMPTY: Record<Stage, string> = {
  needs_review: "Nothing needs review",
  pending: "Nothing queued yet.",
  sent: "No sent prospects yet",
  waiting: "No pending follow-ups",
  replied: "No replies yet",
  booked: "No meetings booked yet",
  not_interested: "No rejections yet",
  bounced: "No bounces yet",
  failed: "No failed sends",
};

const STAGE_EMPTY_SUB: Record<Stage, string> = {
  needs_review: "Drafts with an unverified email, weak research or a generic template wait here.",
  pending: "Import prospects and create a campaign to fill this column.",
  sent: "Send a message to move prospects here.",
  waiting: "Replies will appear here once prospects respond or reach their follow-up date.",
  replied: "Replies will appear here once prospects respond.",
  booked: "Booked meetings will appear here once prospects confirm a time.",
  not_interested: "Prospects who clearly declined will land here automatically -- no follow-up is sent.",
  bounced: "Emails the recipient's server rejected as undeliverable land here -- no follow-up is sent. Fix the address and re-open the card to try again.",
  failed: "Failed sends will appear here if delivery errors out.",
};

// How a classified reply reads on a card. `out_of_office` and `bounce` are
// shown in a muted tone because they are explicitly NOT replies -- mail
// arrived, but no human answered, and the card deliberately did not move.
const INTENT_LABEL: Record<ReplyIntent, string> = {
  interested: "Interested",
  booked: "Booked",
  not_interested: "Not interested",
  out_of_office: "Out of office",
  bounce: "Bounced",
  unclear: "Needs a look",
};

const INTENT_TONE: Record<ReplyIntent, "mint" | "violet" | "amber" | "dim"> = {
  interested: "mint",
  booked: "violet",
  not_interested: "amber",
  out_of_office: "dim",
  bounce: "dim",
  unclear: "amber",
};

interface Props {
  campaignId: string;
  campaignName?: string | null;
  onBack: () => void;
}

export function CampaignDetail({ campaignId, campaignName, onBack }: Props) {
  const [activeJob, setActiveJob] = useState<JobSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<OutreachItem | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);

  const [preview, setPreview] = useState<MessagePreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const [scheduleValue, setScheduleValue] = useState("");
  const [scheduling, setScheduling] = useState(false);
  const [confirmDeleteItem, setConfirmDeleteItem] = useState(false);
  const [deletingItem, setDeletingItem] = useState(false);

  const [editOpen, setEditOpen] = useState(false);
  const [editInstruction, setEditInstruction] = useState("");
  // "instruction": tell the assistant what to change; "text": write the subject and message yourself.
  const [editMode, setEditMode] = useState<"instruction" | "text">("instruction");
  const [textSubject, setTextSubject] = useState("");
  const [textBody, setTextBody] = useState("");
  const [editNote, setEditNote] = useState<{ itemId: string; text: string; problem: boolean } | null>(null);
  const [rechecking, setRechecking] = useState(false);
  const [revising, setRevising] = useState(false);
  const [reviseError, setReviseError] = useState<string | null>(null);

  const [redrafting, setRedrafting] = useState(false);
  const [bulkRedrafting, setBulkRedrafting] = useState(false);
  const [bulkRedraftResult, setBulkRedraftResult] = useState<string | null>(null);
  const [sendNote, setSendNote] = useState<string | null>(null);
  const [approving, setApproving] = useState(false);
  const [changingRecipient, setChangingRecipient] = useState(false);
  // "Add contact & write email" for a card with nobody to write to (opened from the card or from its drawer).
  const [addingContactFor, setAddingContactFor] = useState<OutreachItem | null>(null);
  // The company's contact manager, opened for one campaign email (choose its recipient, add contacts, set the default).
  const [managingContactsFor, setManagingContactsFor] = useState<OutreachItem | null>(null);
  const [adding, setAdding] = useState(false);
  // "Add prospects": pick cached companies and put them into THIS campaign as Manual Review cards.
  const [addProspectsOpen, setAddProspectsOpen] = useState(false);
  const [checkingDrafts, setCheckingDrafts] = useState(false);
  // Whether the CSG positioning guide loads. A broken guide confirms nothing, so drafts say less -- never silently.
  const { data: positioningStatus } = useCachedFetch<PositioningStatus>("positioning-status", () => outreachApi.positioningStatus());

  const [campaignScheduleOpen, setCampaignScheduleOpen] = useState(false);
  const [campaignScheduleValue, setCampaignScheduleValue] = useState("");
  const [campaignScheduling, setCampaignScheduling] = useState(false);

  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);

  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [dragOverStage, setDragOverStage] = useState<Stage | null>(null);

  // --- Conversation Agent -------------------------------------------------
  const [convSettings, setConvSettings] = useState<ConversationSettings | null>(null);
  const [checking, setChecking] = useState(false);
  const [tickResult, setTickResult] = useState<TickResult | null>(null);
  const [convOpen, setConvOpen] = useState(false);
  const [thread, setThread] = useState<ItemConversation | null>(null);
  const [threadLoading, setThreadLoading] = useState(false);
  const [draftBusy, setDraftBusy] = useState<string | null>(null);
  const [drafting, setDrafting] = useState(false);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [draftRedrafting, setDraftRedrafting] = useState<string | null>(null);
  const [draftEditOpen, setDraftEditOpen] = useState<string | null>(null);
  const [draftEditInstruction, setDraftEditInstruction] = useState("");
  const [draftRevising, setDraftRevising] = useState(false);
  const [draftReviseError, setDraftReviseError] = useState<string | null>(null);
  // Which inbound messages are showing their full quoted original, instead
  // of the default clean_body -- per message_id, so expanding one reply
  // doesn't affect the others.
  const [expandedQuotes, setExpandedQuotes] = useState<Set<string>>(new Set());
  // The original outreach email is read-only history once an item reaches a
  // conversation stage -- collapsed by default there so the conversation
  // (what actually needs attention) reads first, with the original one
  // click away rather than pushed further down the page.
  const [originalMessageOpen, setOriginalMessageOpen] = useState(false);

  const { data: campaigns } = useCachedFetch<Campaign[]>("campaigns", () => outreachApi.listCampaigns());
  const campaign = campaigns?.find((c) => c.campaign_id === campaignId) ?? null;
  // Fall back to the name carried in via the route (from the campaigns list
  // click, or recovered from the URL slug) so the header shows a real name
  // immediately instead of the raw UUID while the campaigns cache loads.
  const displayName = campaign?.name || campaignName || null;

  useEffect(() => {
    if (!campaign?.name) return;
    const path = routeToPath({ name: "outreach-campaign", campaignId, campaignName: campaign.name });
    if (path !== window.location.pathname) window.history.replaceState(null, "", path);
  }, [campaign?.name, campaignId]);

  const {
    data: itemsData,
    loading,
    refresh: refreshItems,
  } = useCachedFetch<OutreachItem[]>(`campaign-items:${campaignId}`, () => outreachApi.campaignItems(campaignId));
  const items = itemsData ?? [];

  const { data: prospectsData } = useCachedFetch<ImportedProspect[]>("prospects:cards", () => outreachApi.listProspectCards());
  const prospectByDomain = new Map((prospectsData ?? []).map((p) => [p.research_domain, p]));

  useEffect(() => {
    setPreview(null);
    setPreviewError(null);
    setScheduleValue(toLocalInput(selected?.scheduled_at));
    setEditOpen(false);
    setEditInstruction("");
    setReviseError(null);
    setOriginalMessageOpen(false);
    if (!selected || selected.subject || selected.stage !== "pending") return;
    setPreviewLoading(true);
    outreachApi.itemPreview(selected.item_id)
      .then(setPreview)
      .catch((e) => setPreviewError(e instanceof Error ? e.message : String(e)))
      .finally(() => setPreviewLoading(false));
  }, [selected]);

  // Load the toggle state once per campaign. A campaign that has never been
  // configured reads as disabled rather than 404-ing, so this always resolves.
  useEffect(() => {
    let cancelled = false;
    outreachApi.conversationSettings(campaignId)
      .then((s) => { if (!cancelled) setConvSettings(s); })
      .catch(() => { if (!cancelled) setConvSettings(null); });
    return () => { cancelled = true; };
  }, [campaignId]);

  // Load the thread whenever a card in a conversation stage is opened.
  useEffect(() => {
    setThread(null);
    setConvOpen(false);
    setDraftError(null);
    setDraftEditOpen(null);
    setDraftEditInstruction("");
    setDraftReviseError(null);
    setExpandedQuotes(new Set());
    if (!selected) return;
    if (!["sent", "waiting", "replied", "booked", "not_interested", "bounced"].includes(selected.stage)) return;

    let cancelled = false;
    setThreadLoading(true);
    outreachApi.itemConversation(selected.item_id)
      .then((t) => {
        if (cancelled) return;
        setThread(t);
        // Open by default whenever there's something to actually read --
        // a reply that arrived is exactly the thing this drawer exists to
        // surface, not something to hide behind an extra click.
        if (t.messages.length > 0) setConvOpen(true);
      })
      .catch(() => { if (!cancelled) setThread(null); })
      .finally(() => { if (!cancelled) setThreadLoading(false); });
    return () => { cancelled = true; };
  }, [selected]);

  // Optimistic: the switch flips the instant it's clicked, not after a
  // round-trip. A settings PATCH is a single boolean write with nothing else
  // to compute, so there is no reason the UI should visibly wait on it --
  // waiting on it is what made the toggle feel slow. Rolled back to the
  // pre-click state only if the request actually fails.
  async function updateConversationSettings(patchBody: Partial<ConversationSettings>) {
    const previous = convSettings;
    setConvSettings((cur) => (cur ? { ...cur, ...patchBody } : cur));
    setError(null);
    try {
      const updated = await outreachApi.setConversationSettings(campaignId, patchBody);
      setConvSettings(updated);
    } catch (e) {
      setConvSettings(previous);
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  // Polling status line: last/next sync and the interval. Re-read every
  // minute (cheap GET) so "next sync" stays honest without a manual refresh;
  // when the scheduler completes a cycle the board is refreshed too.
  const [automation, setAutomation] = useState<AutomationStatus | null>(null);
  const lastSyncSeen = useRef<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    const load = () =>
      outreachApi.automationStatus()
        .then((st) => {
          if (cancelled) return;
          setAutomation(st);
          if (lastSyncSeen.current && st.last_success_at && st.last_success_at !== lastSyncSeen.current) {
            refreshItems();
          }
          lastSyncSeen.current = st.last_success_at;
        })
        .catch(() => { /* status is informational; never block the page */ });
    load();
    const id = window.setInterval(load, 60_000);
    return () => { cancelled = true; window.clearInterval(id); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [campaignId]);

  // Optimistic like the Conversation Agent switch; persisted server-side, so
  // it survives restarts. Off stops scheduled cycles only -- manual buttons
  // and all stored state are untouched.
  async function handleAutoSyncToggle() {
    if (!automation) return;
    const previous = automation;
    setAutomation({ ...automation, enabled: !automation.enabled });
    try {
      setAutomation(await outreachApi.setAutomationEnabled(!previous.enabled));
    } catch (e) {
      setAutomation(previous);
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleIntervalChange(minutes: number) {
    try {
      setAutomation(await outreachApi.setAutomationInterval(minutes));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  // One conversation cycle, run now. Synchronous: a tick is a short IMAP
  // fetch plus a few per-item decisions, and the button is more useful
  // reporting what happened than handing back a job id.
  async function handleCheckReplies() {
    setChecking(true);
    setError(null);
    setTickResult(null);
    try {
      const result = await outreachApi.conversationTick(campaignId);
      setTickResult(result);
      // Cards may have moved, so the board needs re-reading.
      if (result.advanced > 0 || result.moved_to_waiting > 0) refreshItems();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setChecking(false);
    }
  }

  async function handleSendDraft(messageId: string) {
    if (!selected) return;
    setDraftBusy(messageId);
    setError(null);
    try {
      await outreachApi.sendConversationDraft(messageId);
      setThread(await outreachApi.itemConversation(selected.item_id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setDraftBusy(null);
    }
  }

  async function handleDiscardDraft(messageId: string) {
    if (!selected) return;
    setDraftBusy(messageId);
    setError(null);
    try {
      await outreachApi.discardConversationDraft(messageId);
      setThread(await outreachApi.itemConversation(selected.item_id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setDraftBusy(null);
    }
  }

  // Regenerate a pending draft from scratch -- same "try again" idea as the
  // cold-outreach Re-draft button.
  async function handleRedraftDraft(messageId: string) {
    if (!selected) return;
    setDraftRedrafting(messageId);
    setDraftError(null);
    try {
      await outreachApi.redraftConversationDraft(messageId);
      setThread(await outreachApi.itemConversation(selected.item_id));
    } catch (e) {
      setDraftError(e instanceof Error ? e.message : String(e));
    } finally {
      setDraftRedrafting(null);
    }
  }

  async function handleReviseDraft(messageId: string) {
    if (!selected || !draftEditInstruction.trim()) return;
    setDraftRevising(true);
    setDraftReviseError(null);
    try {
      await outreachApi.reviseConversationDraft(messageId, draftEditInstruction);
      setThread(await outreachApi.itemConversation(selected.item_id));
      setDraftEditOpen(null);
      setDraftEditInstruction("");
    } catch (e) {
      setDraftReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setDraftRevising(false);
    }
  }

  // Compose a reply to the latest inbound message on demand -- covers the
  // case where a tick's automatic drafting attempt failed (LLM error/
  // timeout) or never ran (the agent was off when the reply arrived), so a
  // missing draft is never a dead end.
  async function handleDraftReply() {
    if (!selected) return;
    setDrafting(true);
    setDraftError(null);
    try {
      await outreachApi.draftConversationReply(selected.item_id);
      setThread(await outreachApi.itemConversation(selected.item_id));
    } catch (e) {
      setDraftError(e instanceof Error ? e.message : String(e));
    } finally {
      setDrafting(false);
    }
  }

  function toggleQuote(messageId: string) {
    setExpandedQuotes((cur) => {
      const next = new Set(cur);
      if (next.has(messageId)) next.delete(messageId);
      else next.add(messageId);
      return next;
    });
  }

  const pendingCount = items.filter((i) => i.stage === "pending").length;
  const heldAtSend = items.filter((i) => i.stage === "pending" && i.send_blocked).length;
  const sentCount = items.filter((i) => i.stage === "sent").length;
  const busy = activeJob?.status === "running" || activeJob?.status === "pending";
  const isDraft = sentCount === 0 && items.every((i) => i.stage === "pending" || i.stage === "needs_review" || i.stage === "failed");

  const pendingItems = items.filter((i) => i.stage === "pending");
  const holdBanner = holdSummary(items);
  const qualityBanner = qualitySummary(items);
  const uncheckedBanner = uncheckedSummary(items);
  const sendBlockBanner = sendBlockSummary(items);
  const genericPendingCount = items.filter(
    (i) => (i.stage === "pending" || i.stage === "needs_review") && i.personalized_from === "template_only",
  ).length;
  const campaignScheduledAt = pendingItems.length > 0 && pendingItems.every((i) => i.scheduled_at === pendingItems[0].scheduled_at)
    ? pendingItems[0].scheduled_at
    : null;

  async function handleSend() {
    setError(null);
    setSendNote(null);
    try {
      const resp = await outreachApi.startSend(campaignId);
      if (!resp.job_id) return;
      setActiveJob({
        job_id: resp.job_id, kind: "send", campaign_id: campaignId, status: "pending",
        done: 0, total: resp.items || 0, current_domain: null, result: null, error: null,
      });
      const ws = outreachApi.jobSocket(resp.job_id, (snap) => {
        setActiveJob(snap);
        if (snap.status === "done" || snap.status === "error") {
          ws.close();
          setSendNote(describeSendResult(snap.result));
          refreshItems();
          invalidate("outreach-analytics");
          setTimeout(() => setActiveJob((cur) => (cur?.job_id === resp.job_id ? null : cur)), 4000);
        }
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  // Optimistic: patch the cached items list immediately so both the drawer
  // buttons and the drag-and-drop columns react instantly instead of
  // waiting on the API round trip + refetch. Rolled back via invalidate()
  // (forces a real refetch) if the request turns out to have failed.
  function advanceStage(item: OutreachItem, stage: "waiting" | "replied" | "booked" | "not_interested" | "bounced") {
    const itemsKey = `campaign-items:${campaignId}`;
    patch<OutreachItem[]>(itemsKey, (cur) =>
      (cur ?? []).map((i) => (i.item_id === item.item_id ? { ...i, stage } : i)),
    );
    setSelected(null);
    outreachApi.setItemStage(item.item_id, stage)
      .then(() => invalidate("outreach-analytics"))
      .catch((e) => {
        setError(e instanceof Error ? e.message : String(e));
        invalidate(itemsKey);
      });
  }

  // Drag-and-drop between the manual post-send columns (Waiting/Replied/
  // Booked/Failed), as an alternative to opening a card and picking a stage
  // button. Only these four are droppable -- pending/sent/needs_review stay
  // agent-owned (see AGENT_OWNED_STAGES) and are never set by dragging.
  function handleCardDrop(item: OutreachItem, stage: Stage) {
    setDragOverStage(null);
    setDraggingId(null);
    if (item.stage === stage) return;
    if (stage !== "waiting" && stage !== "replied" && stage !== "booked" && stage !== "not_interested") return;
    advanceStage(item, stage);
  }

  async function handleSchedule(item: OutreachItem, value: string) {
    setScheduling(true);
    setError(null);
    try {
      const iso = value ? new Date(value).toISOString() : null;
      const saved = await outreachApi.scheduleItem(item.item_id, iso);
      if (iso) setSendNote(senderWarning(saved.sender_checked_at));
      setSelected((cur) => (cur ? { ...cur, scheduled_at: iso } : cur));
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
        (cur ?? []).map((i) => (i.item_id === item.item_id ? { ...i, scheduled_at: iso } : i)),
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setScheduling(false);
    }
  }

  async function handleScheduleCampaign() {
    setCampaignScheduling(true);
    setError(null);
    try {
      const iso = campaignScheduleValue ? new Date(campaignScheduleValue).toISOString() : null;
      const saved = await outreachApi.scheduleCampaign(campaignId, iso);
      if (iso) setSendNote(senderWarning(saved.sender_checked_at));
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
        (cur ?? []).map((i) => (i.stage === "pending" ? { ...i, scheduled_at: iso } : i)),
      );
      setCampaignScheduleOpen(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setCampaignScheduling(false);
    }
  }

  async function handleCancelCampaignSchedule() {
    setCampaignScheduling(true);
    setError(null);
    try {
      await outreachApi.scheduleCampaign(campaignId, null);
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
        (cur ?? []).map((i) => (i.stage === "pending" ? { ...i, scheduled_at: null } : i)),
      );
      setCampaignScheduleValue("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setCampaignScheduling(false);
    }
  }

  async function handleRename() {
    const name = renameValue.trim();
    if (!name) return;
    setRenaming(true);
    setRenameError(null);
    try {
      await outreachApi.renameCampaign(campaignId, name);
      patch<Campaign[]>("campaigns", (cur) =>
        (cur ?? []).map((c) => (c.campaign_id === campaignId ? { ...c, name } : c)),
      );
      invalidate("outreach-analytics");
      const path = routeToPath({ name: "outreach-campaign", campaignId, campaignName: name });
      if (path !== window.location.pathname) window.history.replaceState(null, "", path);
      setRenameOpen(false);
    } catch (e) {
      setRenameError(e instanceof Error ? e.message : String(e));
    } finally {
      setRenaming(false);
    }
  }

  // One place that applies what the server says after a draft changed (instruction edit, text saved by
  // hand, re-check): the card, the open drawer and the board all take the stage and hold reasons the
  // server just computed, so a card that left review shows as Pending without a reload.
  function applyEdit(outcome: Parameters<typeof cardPatch>[0], draft: Parameters<typeof cardPatch>[1]) {
    if (!selected) return;
    const fields = cardPatch(outcome, draft);
    setPreview({ subject: draft.subject, body: draft.body, personalized_from: draft.personalized_from });
    setSelected((cur) => (cur ? { ...cur, ...fields } : cur));
    patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
      (cur ?? []).map((i) => (i.item_id === selected.item_id ? { ...i, ...fields } : i)),
    );
    invalidate(`campaign-items:${campaignId}`);
    invalidate("outreach-analytics");
    const text = editOutcomeText(outcome);
    setEditNote(text ? { itemId: selected.item_id, text, problem: editNeedsWork(outcome) } : null);
  }

  async function handleRevise() {
    if (!selected || !editInstruction.trim()) return;
    setRevising(true);
    setReviseError(null);
    try {
      const revised = await outreachApi.reviseItem(selected.item_id, editInstruction.trim());
      if (revised.applied === false) {
        // The change would have added a claim the research or the approved CSG positioning does not support:
        // the email is exactly as it was, and the reviewer is told why.
        setEditNote({ itemId: selected.item_id, text: reviseNotice(revised) ?? "The change was not applied.", problem: true });
      } else {
        applyEdit(revised, revised);
        const notice = reviseNotice(revised);
        if (notice) {
          setEditNote((cur) => ({
            itemId: selected.item_id, text: [cur?.itemId === selected.item_id ? cur.text : "", notice].filter(Boolean).join(" "),
            problem: cur?.problem ?? false,
          }));
        }
      }
      setEditOpen(false);
      setEditInstruction("");
    } catch (e) {
      setReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setRevising(false);
    }
  }

  async function handleSaveText() {
    if (!selected || !textSubject.trim() || !textBody.trim()) return;
    setRevising(true);
    setReviseError(null);
    try {
      const saved = await outreachApi.saveDraft(selected.item_id, textSubject, textBody);
      applyEdit(saved, saved);
      setEditOpen(false);
    } catch (e) {
      setReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setRevising(false);
    }
  }

  async function handleRecheck() {
    if (!selected) return;
    setRechecking(true);
    setReviseError(null);
    try {
      const checked = await outreachApi.recheckItem(selected.item_id);
      applyEdit(checked, checked);
      if (!editOutcomeText(checked)) setEditNote({ itemId: selected.item_id, text: "Checked: nothing about this card changed.", problem: false });
    } catch (e) {
      setReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setRechecking(false);
    }
  }

  async function handleRedraft() {
    if (!selected) return;
    setRedrafting(true);
    setReviseError(null);
    try {
      const redrafted = await outreachApi.redraftItem(selected.item_id);
      setPreview(redrafted);
      // A failed re-draft keeps the previous email: say so and why, and leave the card's own reason alone.
      if (redrafted.kept_existing_draft) setReviseError(keptDraftNotice(redrafted.draft_failure));
      // The card, the open drawer and the board all take what the server says about the NEW text: the draft, the
      // automatic check of it (the chip), and why the card is still held -- not only the subject and body.
      const fields = redraftPatch(redrafted);
      setSelected((cur) => (cur ? { ...cur, ...fields } : cur));
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
        (cur ?? []).map((i) => (i.item_id === selected.item_id ? { ...i, ...fields } : i)),
      );
      invalidate(`campaign-items:${campaignId}`);
      invalidate("outreach-analytics");
    } catch (e) {
      setReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setRedrafting(false);
    }
  }

  // A person picked another contact. The server already changed the prospect and the item (greeting, address,
  // audit trail) and put the item back in Needs Review; mirror that on screen without a reload.
  function handleRecipientChanged(result: RecipientChangeResult) {
    const { changed: _changed, greeting_updated: _greeting, previous_recipient: _previous, ...fields } = result;
    if (!selected) return;
    setSelected((cur) => (cur ? { ...cur, ...fields } : cur));
    if (result.subject != null && result.body != null) {
      setPreview({ subject: result.subject, body: result.body, personalized_from: result.personalized_from ?? "pain_summary" });
    }
    patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
      (cur ?? []).map((i) => (i.item_id === selected.item_id ? { ...i, ...fields } : i)),
    );
    invalidate(`campaign-items:${campaignId}`);
    invalidate("outreach-analytics");
  }

  // A person typed a contact and/or wrote the email by hand. The server already saved it on the existing prospect
  // and item (unverified, still Manual Review, nothing approved or sent); mirror what it says without a reload.
  function handleManualContactSaved(result: ManualContactResult) {
    const keys: (keyof OutreachItem)[] = [
      "stage", "to_email", "subject", "body", "personalized_from", "recipient", "recipient_status", "verification",
      "recipient_approved", "send_blocked", "hold_reasons", "recipient_name", "recipient_position",
      "recipient_suitable", "recipient_why", "recipient_chosen_by_person", "draft_quality",
    ];
    const fields = Object.fromEntries(keys.filter((k) => k in result).map((k) => [k, result[k]])) as Partial<OutreachItem>;
    setSelected((cur) => (cur && cur.item_id === result.item_id ? { ...cur, ...fields } : cur));
    if (selected?.item_id === result.item_id && result.subject != null && result.body != null) {
      setPreview({ subject: result.subject, body: result.body, personalized_from: result.personalized_from ?? "manual_edit" });
    }
    patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
      (cur ?? []).map((i) => (i.item_id === result.item_id ? { ...i, ...fields } : i)),
    );
    invalidate(`campaign-items:${campaignId}`);
    invalidate("prospects");
    invalidate("outreach-analytics");
  }

  async function handleApprove() {
    if (!selected) return;
    setApproving(true);
    setReviseError(null);
    try {
      await outreachApi.approveItem(selected.item_id);
      const to_email = selected.recipient ?? selected.to_email;
      const cleared = { stage: "pending" as const, to_email, send_blocked: false,
                        recipient_approved: selected.recipient_status === "unverified", hold_reasons: [] };
      setSelected((cur) => (cur ? { ...cur, ...cleared } : cur));
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) =>
        (cur ?? []).map((i) => (i.item_id === selected.item_id ? { ...i, ...cleared } : i)),
      );
      invalidate(`campaign-items:${campaignId}`);
      invalidate("outreach-analytics");
    } catch (e) {
      // A refusal can mean the recipient changed; reload so the card shows the current one.
      invalidate(`campaign-items:${campaignId}`);
      setReviseError(e instanceof Error ? e.message : String(e));
    } finally {
      setApproving(false);
    }
  }

  // Companies imported (or re-imported) after the campaign was made: this drafts an item for each one that has none
  // yet, with or without a contact (one without waits in Manual Review as "Contact needed"). It sends nothing.
  async function handleAddProspects() {
    if (!campaign?.research_run_id) return;
    setAdding(true);
    setBulkRedraftResult(null);
    setError(null);
    try {
      const { item_count } = await outreachApi.createCampaign({
        research_run_id: campaign.research_run_id,
        campaign_id: campaignId,
      });
      const added = Math.max(item_count - items.length, 0);
      setBulkRedraftResult(
        added
          ? `Added ${added} prospect${added === 1 ? "" : "s"}. Nothing was sent.`
          : "Nothing to add: every imported company of this run already has an item in a campaign. To bring in more companies or newly found contacts, import the run again from Prospects first.",
      );
      invalidate(`campaign-items:${campaignId}`);
      invalidate("prospects");
      invalidate("outreach-analytics");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setAdding(false);
    }
  }

  // Companies a person picked from the cache now have a Manual Review card here. Nothing was approved or sent.
  function handleProspectsAdded(report: Parameters<typeof addSummary>[0]) {
    invalidate(`campaign-items:${campaignId}`);
    invalidate("prospects");
    invalidate("campaigns");
    invalidate("outreach-analytics");
    setBulkRedraftResult(addSummary(report).lines.join(" "));
  }

  // Drafts made before the automatic check existed: check them now (no model call; nothing about a card changes).
  async function handleCheckDrafts() {
    setCheckingDrafts(true);
    setError(null);
    try {
      const res = await outreachApi.checkCampaignDrafts(campaignId);
      invalidate(`campaign-items:${campaignId}`);
      setBulkRedraftResult(
        res.checked ? `Checked ${res.checked} draft${res.checked === 1 ? "" : "s"}. Nothing about any card changed.`
          : "Every unsent draft already has a check.");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setCheckingDrafts(false);
    }
  }

  async function handleBulkRedraft() {
    setBulkRedrafting(true);
    setBulkRedraftResult(null);
    setError(null);
    try {
      const res = await outreachApi.redraftGenericItems(campaignId);
      invalidate(`campaign-items:${campaignId}`);
      invalidate("outreach-analytics");
      setBulkRedraftResult(bulkRedraftSummary(res));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBulkRedrafting(false);
    }
  }

  async function handleDeleteItem() {
    if (!selected) return;
    const itemId = selected.item_id;
    setConfirmDeleteItem(false);
    setDeletingItem(true);
    setError(null);
    setSelected(null);
    try {
      await outreachApi.deleteItem(itemId);
      patch<OutreachItem[]>(`campaign-items:${campaignId}`, (cur) => (cur ?? []).filter((i) => i.item_id !== itemId));
      invalidate("outreach-analytics");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      invalidate(`campaign-items:${campaignId}`);
    } finally {
      setDeletingItem(false);
    }
  }

  async function confirmDeleteCampaign() {
    setConfirmDelete(false);
    setDeleting(true);
    setError(null);
    try {
      await outreachApi.deleteCampaign(campaignId);
      patch<Campaign[]>("campaigns", (cur) => (cur ?? []).filter((c) => c.campaign_id !== campaignId));
      invalidate("outreach-analytics");
      onBack();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setDeleting(false);
    }
  }

  const byStage = (stage: Stage) => items.filter((i) => i.stage === stage);

  return (
    <>
      <button type="button" className="back-link" onClick={onBack}>
        <Icon name="chevronLeft" size={15} />
        Back to campaigns
      </button>

      <div className="page-head">
        <div className="page-head-text">
          <p className="breadcrumb">Outreach Agent / Campaigns / <span>{displayName || campaignId}</span></p>
          <h1>
            {displayName || campaignId}
            <span className={`status-pill${isDraft ? " status-pill--draft" : " status-pill--live"}`}>
              {isDraft ? "Draft" : "Active"}
            </span>
          </h1>
          <p>7-stage pipeline for research-based outreach.</p>
        </div>
        <div className="page-head-actions">
          {/* Conversation Agent toggle. Switching it on never sends anything
              by itself -- auto_reply is a separate switch in the kebab menu. */}
          <div className="conv-toggle">
            <button
              type="button"
              className={`conv-switch${convSettings?.enabled ? " conv-switch--on" : ""}`}
              role="switch"
              aria-checked={convSettings?.enabled ?? false}
              aria-label="Conversation Agent"
              disabled={!convSettings}
              onClick={() => updateConversationSettings({ enabled: !convSettings?.enabled })}
            >
              <span className="conv-switch-knob" />
            </button>
            <div className="conv-toggle-text">
              <span className="conv-toggle-label">Conversation Agent</span>
              <span className="conv-toggle-state">
                {!convSettings
                  ? "…"
                  : convSettings.enabled
                    ? convSettings.auto_reply ? "On · auto-replying" : "On · drafts only"
                    : "Off · manual"}
              </span>
            </div>
          </div>

          <button
            type="button"
            className="ghost"
            onClick={handleCheckReplies}
            disabled={checking || !convSettings?.enabled}
            title={
              convSettings?.enabled
                ? "Fetch replies, classify them, and advance cards"
                : "Switch the Conversation Agent on to check for replies"
            }
          >
            <Icon name="mail" size={15} />
            {checking ? "Checking…" : "Check replies"}
          </button>

          {campaign && (
            <button type="button" className="ghost" onClick={() => setAddProspectsOpen(true)}
                    title="Put prospects you have imported into this campaign as Manual Review cards. Nothing is approved or sent.">
              <Icon name="plus" size={15} />
              Add prospects
            </button>
          )}

          <button type="button" className="mint" onClick={handleSend} disabled={busy || pendingCount === 0}>
            <Icon name="send" size={15} />
            {busy ? "Sending…" : `Send ${pendingCount - heldAtSend} pending${heldAtSend ? ` (${heldAtSend} will be held)` : ""}`}
          </button>
          <div className="menu-wrap">
            <button
              type="button"
              className="ghost menu-trigger"
              title="More actions"
              disabled={deleting}
              onClick={() => setMenuOpen((v) => !v)}
            >
              <Icon name="more" size={16} />
            </button>
            {menuOpen && (
              <>
                <div className="menu-backdrop" onClick={() => setMenuOpen(false)} />
                <div className="menu-popover">
                  <button
                    type="button"
                    className="menu-item"
                    onClick={() => {
                      setMenuOpen(false);
                      setCampaignScheduleValue(toLocalInput(campaignScheduledAt));
                      setCampaignScheduleOpen(true);
                    }}
                  >
                    <Icon name="clock" size={14} />
                    Schedule campaign
                  </button>
                  {campaignScheduledAt && (
                    <button
                      type="button"
                      className="menu-item"
                      onClick={() => {
                        setMenuOpen(false);
                        handleCancelCampaignSchedule();
                      }}
                    >
                      <Icon name="close" size={14} />
                      Cancel schedule
                    </button>
                  )}
                  <button
                    type="button"
                    className="menu-item"
                    onClick={() => {
                      setMenuOpen(false);
                      setRenameValue(displayName || "");
                      setRenameError(null);
                      setRenameOpen(true);
                    }}
                  >
                    <Icon name="edit" size={14} />
                    Rename campaign
                  </button>
                  {campaign?.research_run_id && (
                    <button
                      type="button"
                      className="menu-item"
                      disabled={adding}
                      onClick={() => {
                        setMenuOpen(false);
                        handleAddProspects();
                      }}
                    >
                      <Icon name="plus" size={14} />
                      {adding ? "Adding…" : "Add newly contactable prospects"}
                    </button>
                  )}
                  {genericPendingCount > 0 && (
                    <button
                      type="button"
                      className="menu-item"
                      disabled={bulkRedrafting}
                      onClick={() => {
                        setMenuOpen(false);
                        handleBulkRedraft();
                      }}
                    >
                      <Icon name="sparkle" size={14} />
                      {bulkRedrafting ? "Re-drafting…" : `Re-draft ${genericPendingCount} generic`}
                    </button>
                  )}
                  {convSettings?.enabled && (
                    <button
                      type="button"
                      className="menu-item"
                      onClick={() => {
                        setMenuOpen(false);
                        updateConversationSettings({ auto_reply: !convSettings.auto_reply });
                      }}
                    >
                      <Icon name={convSettings.auto_reply ? "close" : "sparkle"} size={14} />
                      {convSettings.auto_reply
                        ? "Stop auto-replying (draft instead)"
                        : "Let the agent send replies"}
                    </button>
                  )}
                  <button
                    type="button"
                    className="menu-item menu-item--danger"
                    onClick={() => {
                      setMenuOpen(false);
                      setConfirmDelete(true);
                    }}
                  >
                    <Icon name="trash" size={14} />
                    Delete campaign
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      </div>

      {error && <p className="error-text">{error}</p>}

      <div className="sync-card" data-testid="automation-status">
        <div className="sync-card-head">
          <button
            type="button"
            className={`conv-switch${automation?.enabled ? " conv-switch--on" : ""}`}
            role="switch"
            aria-checked={automation?.enabled ?? false}
            aria-label="Automatic Sync"
            disabled={!automation}
            onClick={handleAutoSyncToggle}
          >
            <span className="conv-switch-knob" />
          </button>
          <div className="sync-card-title">
            <strong>Automatic Sync</strong>
            <span className={`sync-pill${automation?.enabled ? " sync-pill--on" : ""}`}>
              {automation ? (automation.enabled ? "On" : "Off") : "…"}
            </span>
          </div>
          {automation && (
            <label className="sync-card-interval">
              Sync every
              <select
                value={automation.interval_minutes}
                onChange={(e) => handleIntervalChange(Number(e.target.value))}
              >
                {[5, 10, 15, 30, 60, 120, 360].includes(automation.interval_minutes)
                  ? null
                  : <option value={automation.interval_minutes}>{automation.interval_minutes}</option>}
                {[5, 10, 15, 30, 60, 120, 360].map((m) => (
                  <option key={m} value={m}>{m} min</option>
                ))}
              </select>
            </label>
          )}
        </div>

        {automation ? (
          <div className="sync-card-stats">
            <div className="sync-stat">
              <span className="sync-stat-label">Inbox synced</span>
              <span className="sync-stat-value">{fmtUtc(automation.last_inbox_success_at)}</span>
            </div>
            <div className="sync-stat">
              <span className="sync-stat-label">Calendly synced</span>
              <span className="sync-stat-value">{fmtUtc(automation.last_calendly_success_at)}</span>
            </div>
            <div className="sync-stat">
              <span className="sync-stat-label">Next sync</span>
              <span className="sync-stat-value">
                {!automation.enabled
                  ? "Paused"
                  : !automation.scheduler_enabled
                    ? "Not scheduled"
                    : automation.running ? "Running now" : fmtUtc(automation.next_run_at)}
              </span>
            </div>
            {convSettings && (
              <div className="sync-stat">
                <span className="sync-stat-label">Follow-ups</span>
                <span className="sync-stat-value">
                  {convSettings.enabled && convSettings.auto_reply ? "Sent automatically" : "Drafted for approval"}
                </span>
              </div>
            )}
          </div>
        ) : (
          <p className="hint">Loading sync status…</p>
        )}

        {automation && !automation.enabled && (
          <p className="sync-note">Paused — manual “Check replies” and “Sync Calendly” still work.</p>
        )}
        {automation?.enabled && !automation.scheduler_enabled && (
          <p className="sync-note sync-note--warn">
            The server scheduler isn’t running, so nothing will sync on its own. Set AUTO_SYNC_ENABLED=true on the server.
          </p>
        )}
        {automation?.last_error && (
          <p className="sync-note sync-note--error">Last error: {automation.last_error}</p>
        )}

        {convSettings && (
          <div className="sync-card-foot">
            Schedule: waiting after day {convSettings.followup_after_days} · follow-ups on day{" "}
            {convSettings.followup_days.slice(0, convSettings.max_followups).join(", ")} (a Saturday or Sunday date is
            moved to the following Tuesday) · marked failed on day{" "}
            {convSettings.no_response_after_days}
          </div>
        )}
      </div>

      {bulkRedraftResult && <p className="hint">{bulkRedraftResult}</p>}

      {tickResult && (
        <div className="schedule-banner">
          <Icon name="mail" size={14} />
          <span>
            {!tickResult.enabled
              ? "Conversation Agent is off for this campaign — nothing was checked."
              : tickResult.new_inbound === 0 && tickResult.moved_to_waiting === 0
                ? `No new replies. ${tickResult.fetched} message${tickResult.fetched === 1 ? "" : "s"} checked${
                    tickResult.duplicates > 0 ? `, ${tickResult.duplicates} already processed` : ""
                  }.`
                : [
                    tickResult.new_inbound > 0 && `${tickResult.new_inbound} new repl${tickResult.new_inbound === 1 ? "y" : "ies"}`,
                    tickResult.advanced > 0 && `${tickResult.advanced} card${tickResult.advanced === 1 ? "" : "s"} moved`,
                    tickResult.moved_to_waiting > 0 && `${tickResult.moved_to_waiting} moved to waiting`,
                    tickResult.replies_drafted > 0 && `${tickResult.replies_drafted} repl${tickResult.replies_drafted === 1 ? "y" : "ies"} drafted for review`,
                    tickResult.replies_sent > 0 && `${tickResult.replies_sent} repl${tickResult.replies_sent === 1 ? "y" : "ies"} sent`,
                    tickResult.followups_drafted > 0 && `${tickResult.followups_drafted} follow-up${tickResult.followups_drafted === 1 ? "" : "s"} drafted`,
                    tickResult.followups_sent > 0 && `${tickResult.followups_sent} follow-up${tickResult.followups_sent === 1 ? "" : "s"} sent`,
                  ].filter(Boolean).join(" · ")}
            {tickResult.message ? ` ${tickResult.message}` : ""}
          </span>
          <button type="button" className="schedule-banner-clear" onClick={() => setTickResult(null)}>
            Dismiss
          </button>
        </div>
      )}

      {campaignScheduledAt && (
        <div className="schedule-banner">
          <Icon name="clock" size={14} />
          <span>
            Campaign scheduled for {new Date(campaignScheduledAt).toLocaleString()} — sending still requires
            clicking "Send pending".
          </span>
          <button
            type="button"
            className="schedule-banner-clear"
            onClick={handleCancelCampaignSchedule}
            disabled={campaignScheduling}
          >
            {campaignScheduling ? "Cancelling…" : "Cancel schedule"}
          </button>
        </div>
      )}

      {holdBanner && (
        <div className="schedule-banner">
          <Icon name="info" size={14} />
          <span>{holdBanner}. Open a card in the Needs Review column to see what it needs.</span>
        </div>
      )}
      {positioningStatus && !positioningStatus.ok && (
        <div className="schedule-banner" role="alert" data-testid="positioning-error">
          <Icon name="info" size={14} />
          <span>
            The CSG positioning guide could not be loaded, so no claim about CSG is confirmed and new drafts say only that CSG is
            a recruiting firm. Fix <code>config/csg_positioning.yaml</code>: {(positioningStatus.error ?? "").replace(/\s+/g, " ").trim()}
          </span>
        </div>
      )}
      {uncheckedBanner && (
        <div className="schedule-banner">
          <Icon name="info" size={14} />
          <span>
            {uncheckedBanner} (written before the automatic check existed).{" "}
            <button type="button" className="ghost" onClick={handleCheckDrafts} disabled={checkingDrafts}>
              {checkingDrafts ? "Checking…" : "Check them now"}
            </button>{" "}
            It makes no model call and changes nothing about a card.
          </span>
        </div>
      )}
      {qualityBanner && (
        <div className="schedule-banner">
          <Icon name="info" size={14} />
          <span>{qualityBanner}. It only advises: open a card to see what it found. Nothing is held or blocked by it.</span>
        </div>
      )}
      {sendBlockBanner && (
        <div className="schedule-banner">
          <Icon name="info" size={14} />
          <span>{sendBlockBanner}. Open the card to approve the address, or Send will return it to Needs Review.</span>
        </div>
      )}
      {sendNote && (
        <div className="schedule-banner">
          <Icon name="info" size={14} />
          <span>{sendNote}</span>
        </div>
      )}

      {!loading && items.length === 0 ? (
        <EmptyState icon="send" message="No prospects in this campaign." />
      ) : (
        <>
          <div className="pipeline-stats">
            {STAGE_ORDER.map((stage) => (
              <div className="pipeline-stat" key={stage}>
                <span className={`pipeline-stat-icon pipeline-stat-icon--${STAGE_TONE[stage]}`}>
                  <Icon name={STAGE_ICON[stage]} size={17} />
                </span>
                <div>
                  <div className="pipeline-stat-value">{byStage(stage).length}</div>
                  <div className="pipeline-stat-label">{STAGE_STAT_LABEL[stage]}</div>
                </div>
              </div>
            ))}
          </div>

          <div
            className="kanban-board"
            style={{ "--kanban-cols": STAGE_ORDER.length } as CSSProperties}
          >
            {STAGE_ORDER.map((stage) => {
              const isDropTarget = stage === "waiting" || stage === "replied" || stage === "booked";
              return (
              <div
                className={`kanban-col kanban-col--${STAGE_TONE[stage]}${isDropTarget && dragOverStage === stage ? " kanban-col--drag-over" : ""}`}
                key={stage}
                onDragOver={(e) => {
                  if (!isDropTarget || !draggingId) return;
                  e.preventDefault();
                  e.dataTransfer.dropEffect = "move";
                  if (dragOverStage !== stage) setDragOverStage(stage);
                }}
                onDragLeave={() => {
                  if (dragOverStage === stage) setDragOverStage(null);
                }}
                onDrop={(e) => {
                  if (!isDropTarget) return;
                  e.preventDefault();
                  const item = items.find((i) => i.item_id === draggingId);
                  if (item) handleCardDrop(item, stage);
                }}
              >
                <div className="kanban-col-head">
                  <span className={`kanban-col-title${AGENT_OWNED_STAGES.includes(stage) ? " kanban-col-title--agent" : ""}`}>
                    <span className={`kanban-col-icon kanban-col-icon--${STAGE_TONE[stage]}`}>
                      <Icon name={STAGE_ICON[stage]} size={13} />
                    </span>
                    {STAGE_LABEL[stage]}
                  </span>
                  <span className="kanban-col-count">{byStage(stage).length}</span>
                </div>
                <p className="kanban-col-sub">{STAGE_SUBLABEL[stage]}</p>
                <div className="kanban-col-body">
                  {byStage(stage).map((item) => {
                    const prospect = prospectByDomain.get(item.research_domain);
                    const ready = Boolean(prospect?.pain_summary || prospect?.recommended_angle);
                    const draggable =
                      stage === "sent" || stage === "waiting" || stage === "replied" ||
                      stage === "booked" || stage === "not_interested" || stage === "bounced";
                    return (
                      <button
                        type="button"
                        key={item.item_id}
                        className={`kanban-card${draggable ? " kanban-card--draggable" : ""}${draggingId === item.item_id ? " kanban-card--dragging" : ""}`}
                        onClick={() => setSelected(item)}
                        draggable={draggable}
                        onDragStart={(e) => {
                          if (!draggable) return;
                          e.dataTransfer.effectAllowed = "move";
                          setDraggingId(item.item_id);
                        }}
                        onDragEnd={() => {
                          setDraggingId(null);
                          setDragOverStage(null);
                        }}
                      >
                        {draggable && <span className="kanban-card-drag-handle" title="Drag to move"><Icon name="grip" size={12} /></span>}
                        <div className="kanban-card-head">
                          <Avatar name={prospect?.name || item.research_domain} size="sm" />
                          <div className="kanban-card-headtext">
                            <div className="cell-company-name">{prospect?.name || item.research_domain}</div>
                            <div className="cell-company-domain">{item.to_email || "Contact needed"}</div>
                          </div>
                        </div>
                        <div className="kanban-card-row2">
                          {(item.recipient_name ?? prospect?.contact_name) && (
                            <span className="kanban-card-contact">{item.recipient_name ?? prospect?.contact_name}</span>
                          )}
                          <span className="kanban-source-chip">Research Agent</span>
                        </div>
                        {(prospect?.tier || prospect?.score != null) && (
                          <div className="kanban-card-meta">
                            {prospect?.tier && <span className={`tier-badge tier-${prospect.tier}`}>Tier {prospect.tier}</span>}
                            {prospect?.score != null && <ScorePill score={prospect.score} />}
                          </div>
                        )}
                        {ready && (
                          <div className="kanban-card-ready">
                            <Icon name="check" size={12} />
                            Personalization ready
                          </div>
                        )}
                        {prospect?.recommended_angle && (
                          <div className="kanban-card-angle">
                            <span>Outreach angle:</span> {prospect.recommended_angle}
                          </div>
                        )}
                        {(item.stage === "needs_review" || item.send_blocked) && item.hold_reasons && (
                          <div className="kanban-card-holds">
                            {item.hold_reasons.map((reason) => (
                              <span className="kanban-hold-chip" key={reason}>{HOLD_LABEL[reason]}</span>
                            ))}
                          </div>
                        )}
                        {isUnchecked(item) && (
                          <div className="kanban-card-holds">
                            <span className="kanban-hold-chip"
                                  title="This draft has no automatic check yet. Use “Check them now” above the board.">
                              Draft check: not checked yet
                            </span>
                          </div>
                        )}
                        {(item.stage === "needs_review" || item.stage === "pending") && (() => {
                          const chip = qualityChip(item.draft_quality);
                          return chip && chip.tone !== "ok" && (
                            <div className="kanban-card-holds">
                              <span className={`kanban-hold-chip kanban-hold-chip--${chip.tone}`}
                                    title="Automatic draft check. It only advises; it never holds or blocks approval.">
                                Draft check: {chip.label}
                              </span>
                            </div>
                          );
                        })()}
                        {(() => {
                          const note = pendingNote(item);
                          return note && (
                            <div className="kanban-card-holds">
                              <span className={`kanban-hold-chip kanban-hold-chip--${note.tone}`}>{note.label}</span>
                            </div>
                          );
                        })()}
                        {item.subject && <div className="kanban-card-subject">{item.subject}</div>}
                        {item.error && <div className="kanban-card-error">{item.error}</div>}
                        {needsContact(item) && (
                          // a span, not a button: the card itself is one
                          <span
                            role="button"
                            tabIndex={0}
                            className="kanban-card-action"
                            onClick={(e) => { e.stopPropagation(); setAddingContactFor(item); }}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); setAddingContactFor(item); }
                            }}
                          >
                            <Icon name="users" size={12} /> Add Contact &amp; Write Email
                          </span>
                        )}
                      </button>
                    );
                  })}
                  {byStage(stage).length === 0 && (
                    <div className="kanban-col-empty">
                      <span className={`kanban-col-empty-icon kanban-col-empty-icon--${STAGE_TONE[stage]}`}>
                        <Icon name={STAGE_ICON[stage]} size={18} />
                      </span>
                      <div className="kanban-col-empty-title">{STAGE_EMPTY[stage]}</div>
                      <p className="kanban-col-empty-sub">{STAGE_EMPTY_SUB[stage]}</p>
                    </div>
                  )}
                </div>
              </div>
              );
            })}
          </div>
        </>
      )}

      {selected && (() => {
        const prospect = prospectByDomain.get(selected.research_domain);
        const displaySubject = selected.subject || preview?.subject;
        const displayBody = selected.body || preview?.body;
        const isLiveDraft = selected.stage === "needs_review" || selected.stage === "pending"; // not sent yet -- still editable
        const isConversationStage = ["sent", "waiting", "replied", "booked", "not_interested", "bounced"].includes(selected.stage);

        // The "Message preview/sent" section -- extracted so it can render
        // in its original place for a pre-send item, or further down
        // (collapsed by default) once the item has moved into a
        // conversation stage. Same content and the same Re-draft/Edit
        // affordances either way; only its position and default visibility
        // change with the stage.
        const originalMessageBlock = (
          <>
            <div className="drawer-section-head">
              <h3 className="drawer-section-title">
                {isLiveDraft ? "Message preview" : "Original message"}
              </h3>
              {isLiveDraft && displaySubject && !editOpen && (
                <div style={{ display: "flex", gap: 6 }}>
                  <button type="button" className="drawer-section-action" onClick={handleRedraft} disabled={redrafting}>
                    <Icon name="refresh" size={12} className={redrafting ? "icon-spin" : undefined} />
                    {redrafting ? "Re-drafting…" : "Re-draft"}
                  </button>
                  <button
                    type="button"
                    className="drawer-section-action"
                    onClick={() => {
                      setTextSubject(displaySubject ?? "");
                      setTextBody(displayBody ?? "");
                      setEditNote(null);
                      setEditOpen(true);
                    }}
                  >
                    <Icon name="edit" size={12} />
                    Edit
                  </button>
                </div>
              )}
            </div>
            {isLiveDraft && (
              <p className="hint">
                This hasn't been sent yet — drafted once when the campaign was created, so this preview always
                matches what will actually send. Sending still requires clicking "Send pending" above.
              </p>
            )}
            {isLiveDraft && selected.personalized_from === "template_only" && (
              <p className="hint">
                This is a generic template — every attempt to personalize it failed, including a live web
                search for more information. Click "Re-draft" to try again (useful if the prospect has since
                been qualified or re-imported with fresh research), or write it yourself with "Edit". A better
                message never moves the card by itself: you approve it, and it is never sent until you click
                "Send pending".
              </p>
            )}
            {isLiveDraft && selected.stage === "needs_review" && selected.personalized_from === "revision" &&
              selected.hold_reasons?.includes("awaiting_approval") && (
              <p className="hint">
                Already fixed this message?{" "}
                <button type="button" className="link-button" onClick={handleRecheck} disabled={rechecking}>
                  {rechecking ? "Checking…" : "Check it again"}
                </button>{" "}
                — it only reports whether the message is personalized and what else holds the card; you still approve it.
              </p>
            )}
            {editNote && editNote.itemId === selected.item_id && (
              <p className={editNote.problem ? "error-text" : "hint"} role="status">{editNote.text}</p>
            )}
            {(selected.stage === "needs_review" || selected.stage === "pending") && selected.draft_quality && (() => {
              const chip = qualityChip(selected.draft_quality);
              const lines = qualityLines(selected.draft_quality);
              const similar = selected.draft_quality.similar_to ?? [];
              return (
                <div className="drawer-panel" data-testid="draft-quality">
                  <h4 className="drawer-subsection-title">
                    Draft check{chip ? <span className={`kanban-hold-chip kanban-hold-chip--${chip.tone}`}> {chip.label}</span> : null}
                  </h4>
                  {lines.length === 0
                    ? <p className="hint">No problems found.</p>
                    : <ul className="hint">{lines.map((line) => <li key={line}>{line}</li>)}</ul>}
                  {similar.length > 0 && (
                    <p className="hint">Similar to the email for {[...new Set(similar.map((s) => s.company))].join(", ")}.</p>
                  )}
                  <p className="hint">{QUALITY_FOOTNOTE}</p>
                </div>
              );
            })()}
            {isUnchecked(selected) && (
              <div className="drawer-panel" data-testid="draft-quality">
                <h4 className="drawer-subsection-title">Draft check <span className="kanban-hold-chip"> not checked yet</span></h4>
                <p className="hint">This email was written before the automatic check existed.</p>
                <div className="action-row">
                  <button type="button" onClick={handleCheckDrafts} disabled={checkingDrafts}>
                    {checkingDrafts ? "Checking…" : "Check now"}
                  </button>
                </div>
              </div>
            )}
            {previewLoading && <p className="hint">Drafting…</p>}
            {previewError && <p className="error-text">Couldn't draft a message: {previewError}</p>}
            {reviseError && !editOpen && <p className="error-text">{reviseError}</p>}
            {displaySubject && (
              <>
                <h4 className="drawer-subsection-title">Subject</h4>
                <p className="drawer-subject-line">{displaySubject}</p>
              </>
            )}
            {displayBody && (
              <>
                <h4 className="drawer-subsection-title">Body</h4>
                <div className="quote-box" style={{ whiteSpace: "pre-wrap" }}>{displayBody}</div>
              </>
            )}
            {selected.error && <p className="error-text">{selected.error}</p>}

            {isLiveDraft && editOpen && (
              <div className="edit-draft-box">
                <div className="action-row" role="tablist" aria-label="How to edit">
                  <button type="button" role="tab" aria-selected={editMode === "instruction"}
                    className={editMode === "instruction" ? "mint" : undefined}
                    onClick={() => setEditMode("instruction")} disabled={revising}>
                    Tell the assistant what to change
                  </button>
                  <button type="button" role="tab" aria-selected={editMode === "text"}
                    className={editMode === "text" ? "mint" : undefined}
                    onClick={() => setEditMode("text")} disabled={revising}>
                    Write it yourself
                  </button>
                </div>
                {editMode === "text" ? (
                  <>
                    <p className="hint">
                      Saved exactly as typed. Saving never approves it: the card stays in Needs review until you
                      approve it.
                    </p>
                    <input
                      type="text"
                      className="edit-draft-subject"
                      aria-label="Subject"
                      value={textSubject}
                      onChange={(e) => setTextSubject(e.target.value)}
                    />
                    <textarea
                      className="edit-draft-textarea"
                      aria-label="Message"
                      rows={12}
                      value={textBody}
                      onChange={(e) => setTextBody(e.target.value)}
                    />
                  </>
                ) : (
                  <>
                    <p className="hint">
                      Describe what to change — the existing email will be edited, not rewritten from scratch.
                    </p>
                    <textarea
                      className="edit-draft-textarea"
                      rows={3}
                      placeholder='e.g. "make it shorter" or "mention our AI hiring experience instead"'
                      value={editInstruction}
                      onChange={(e) => setEditInstruction(e.target.value)}
                    />
                  </>
                )}
                {reviseError && <p className="error-text">{reviseError}</p>}
                <div className="action-row">
                  <button
                    type="button"
                    className="mint"
                    onClick={editMode === "text" ? handleSaveText : handleRevise}
                    disabled={revising || (editMode === "text" ? !textSubject.trim() || !textBody.trim() : !editInstruction.trim())}
                  >
                    {revising ? (editMode === "text" ? "Saving…" : "Updating…") : editMode === "text" ? "Save email" : "Update email"}
                  </button>
                  <button type="button" onClick={() => setEditOpen(false)} disabled={revising}>
                    Cancel
                  </button>
                </div>
              </div>
            )}
          </>
        );

        return (
          <div className="drawer-overlay" onClick={() => setSelected(null)}>
            <div className="drawer" onClick={(e) => e.stopPropagation()}>
              <button className="drawer-close" onClick={() => setSelected(null)} type="button" aria-label="Close">
                <Icon name="close" size={16} />
              </button>
              <div className="drawer-head">
                <Avatar name={prospect?.name || selected.research_domain} />
                <div>
                  <h2>{prospect?.name || selected.research_domain}</h2>
                  <div className="cell-company-domain">{selected.research_domain}</div>
                </div>
              </div>

              <div className="drawer-meta">
                <span className={`tier-badge tier-${selected.stage === "pending" ? "D" : "A"}`}>
                  {STAGE_LABEL[selected.stage]}
                </span>
                {prospect?.tier && <span className={`tier-badge tier-${prospect.tier}`}>Tier {prospect.tier}</span>}
                {prospect?.score != null && <ScorePill score={prospect.score} />}
                {selected.scheduled_at && (
                  <span className="meta-chip">
                    <Icon name="clock" size={11} /> Scheduled {new Date(selected.scheduled_at).toLocaleString()}
                  </span>
                )}
              </div>

              <h3 className="drawer-section-title">Contact</h3>
              <div className="drawer-fact-grid">
                <div>
                  <span className="drawer-fact-label">Name</span>
                  <span className="drawer-fact-value">{prospect?.contact_name || "—"}</span>
                </div>
                <div>
                  <span className="drawer-fact-label">Position</span>
                  <span className="drawer-fact-value">{prospect?.contact_position || "—"}</span>
                </div>
                <div>
                  <span className="drawer-fact-label">Email</span>
                  <span className="drawer-fact-value">
                    {selected.to_email ? <a href={`mailto:${selected.to_email}`}>{selected.to_email}</a> : "—"}
                  </span>
                </div>
                <div>
                  <span className="drawer-fact-label">LinkedIn</span>
                  <span className="drawer-fact-value">
                    {prospect?.contact_linkedin_url ? (
                      <a href={prospect.contact_linkedin_url} target="_blank" rel="noreferrer">Profile</a>
                    ) : "—"}
                  </span>
                </div>
              </div>

              <h3 className="drawer-section-title">Company</h3>
              <div className="drawer-fact-grid">
                <div>
                  <span className="drawer-fact-label">Industry</span>
                  <span className="drawer-fact-value">{prospect?.industry || "—"}</span>
                </div>
                <div>
                  <span className="drawer-fact-label">Region</span>
                  <span className="drawer-fact-value">{prospect?.region || "—"}</span>
                </div>
              </div>

              {prospect?.pain_summary && (
                <>
                  <h3 className="drawer-section-title">Pain summary</h3>
                  <div className="quote-box">{prospect.pain_summary}</div>
                </>
              )}

              {prospect?.recommended_angle && (
                <>
                  <h3 className="drawer-section-title">Recommended angle</h3>
                  <div className="angle-box">{prospect.recommended_angle}</div>
                </>
              )}

              {prospect?.open_reqs && prospect.open_reqs.length > 0 ? (
                <>
                  <h3 className="drawer-section-title">Open roles cited</h3>
                  <ul className="drawer-list">
                    {prospect.open_reqs.slice(0, 5).map((r, i) => (
                      <li key={i}>{String((r as Record<string, unknown>).title || "Open role")}</li>
                    ))}
                  </ul>
                </>
              ) : prospect?.hiring_signal === "unknown" ? (
                <>
                  <h3 className="drawer-section-title">Open roles cited</h3>
                  <p className="hint" title={UNCONFIRMED_JOBS_HINT}>
                    Job posting data unavailable for this company (not confirmed as zero openings).
                  </p>
                </>
              ) : null}

              {/* For pre-send items (needs_review/pending) the original
                  message is the main thing on the page and renders here, in
                  its normal place. For anything already in a conversation
                  stage it renders further down, after Conversation and
                  collapsed by default -- see originalMessageBlock below. */}
              {!isConversationStage && originalMessageBlock}

              {(selected.stage === "needs_review" || selected.stage === "pending") && (
                <>
                  <h3 className="drawer-section-title">Recipient</h3>
                  <div className="drawer-panel" data-testid="recipient-panel">
                    {selected.recipient ? (
                      <>
                        <p>
                          <strong>{selected.recipient_name ?? "(no name on record)"}</strong>
                          {" · "}
                          {selected.recipient_position ?? "no job title on record"}
                        </p>
                        <p className="hint">
                          {selected.recipient}{" "}
                          <span className={`recipient-status recipient-status--${verificationLabel(selected.verification).tone}`}>
                            {verificationLabel(selected.verification).label}
                          </span>
                          {selected.recipient_chosen_by_person && <span className="recipient-tag">Chosen manually</span>}
                        </p>
                        {selected.recipient_why && <p className="hint">{selected.recipient_why}</p>}
                        {selected.recipient_suitable === false && (
                          <p className="hint recipient-warning">
                            This person's role is not part of recruiting. Consider changing the recipient.
                          </p>
                        )}
                      </>
                    ) : (
                      <p className="hint">
                        Contact needed. No contact is on file for this company: add one and write the email yourself,
                        or run contact discovery in Research and import the run again.
                      </p>
                    )}
                    <div className="action-row">
                      {needsContact(selected) && (
                        <button type="button" className="mint" onClick={() => setAddingContactFor(selected)}>
                          <Icon name="users" size={14} /> Add Contact &amp; Write Email
                        </button>
                      )}
                      <button type="button" onClick={() => setChangingRecipient(true)}>
                        <Icon name="users" size={14} /> Change recipient
                      </button>
                      <button type="button" onClick={() => setManagingContactsFor(selected)}>
                        <Icon name="users" size={14} /> Manage contacts
                      </button>
                    </div>
                  </div>
                </>
              )}

              {selected.stage === "needs_review" && (
                <>
                  <h3 className="drawer-section-title">Approval needed</h3>
                  <div className="drawer-panel drawer-panel--attention">
                    {(selected.hold_reasons ?? ["awaiting_approval" as const]).map((reason) => (
                      <p className="hint" key={reason}>{holdExplanation(reason, selected)}</p>
                    ))}
                    {selected.recipient && (
                      <p className="hint">Approving makes this ready to send to <strong>{selected.recipient}</strong>.</p>
                    )}
                    <div className="action-row">
                      <button
                        type="button"
                        className="mint"
                        onClick={handleApprove}
                        disabled={approving || selected.recipient_status === "missing"}
                      >
                        <Icon name="check" size={14} />
                        {approving ? "Approving…" : "Approve → move to Pending"}
                      </button>
                    </div>
                  </div>
                </>
              )}

              {selected.stage === "pending" && selected.send_blocked && (
                <>
                  <h3 className="drawer-section-title">Send will hold this</h3>
                  <div className="drawer-panel drawer-panel--attention">
                    {(selected.hold_reasons ?? []).map((reason) => (
                      <p className="hint" key={reason}>{HOLD_EXPLANATION[reason]}</p>
                    ))}
                    {selected.recipient && selected.recipient_status === "unverified" && (
                      <div className="action-row">
                        <button type="button" className="mint" onClick={handleApprove} disabled={approving}>
                          <Icon name="check" size={14} />
                          {approving ? "Approving…" : `Approve sending to ${selected.recipient}`}
                        </button>
                      </div>
                    )}
                  </div>
                </>
              )}

              {selected.stage === "pending" && (
                <>
                  <h3 className="drawer-section-title">Schedule send</h3>
                  <div className="drawer-panel">
                    <p className="hint">
                      This approved email is sent automatically at the chosen time (your local time). Editing it
                      takes it back to review and cancels the schedule.
                    </p>
                    <div className="field-row">
                      <div className="field-group">
                        <input
                          type="datetime-local"
                          value={scheduleValue}
                          onChange={(e) => setScheduleValue(e.target.value)}
                        />
                      </div>
                    </div>
                    <div className="action-row">
                      <button type="button" onClick={() => handleSchedule(selected, scheduleValue)} disabled={scheduling}>
                        <Icon name="clock" size={14} />
                        {scheduling ? "Saving…" : selected.scheduled_at ? "Update schedule" : "Set schedule"}
                      </button>
                      {selected.scheduled_at && (
                        <button
                          type="button"
                          onClick={() => {
                            setScheduleValue("");
                            handleSchedule(selected, "");
                          }}
                          disabled={scheduling}
                        >
                          Clear
                        </button>
                      )}
                    </div>
                  </div>
                </>
              )}

              {["sent", "waiting", "replied", "booked", "not_interested", "bounced"].includes(selected.stage) && (
                <>
                  <div className="drawer-section-head">
                    <h3 className="drawer-section-title">Conversation</h3>
                    {thread && thread.messages.length > 0 && (
                      <button
                        type="button"
                        className="drawer-section-action"
                        onClick={() => setConvOpen((v) => !v)}
                      >
                        <Icon name={convOpen ? "close" : "mail"} size={12} />
                        {convOpen ? "Hide" : `Show ${thread.messages.length}`}
                      </button>
                    )}
                  </div>

                  {threadLoading && <p className="hint">Loading conversation…</p>}

                  {thread && thread.messages.length === 0 && !threadLoading && (
                    <p className="hint">
                      No replies recorded yet.{" "}
                      {convSettings?.enabled
                        ? 'Click "Check replies" above to fetch from the inbox.'
                        : "The Conversation Agent is off — switch it on to detect replies automatically, or move this card by hand below."}
                    </p>
                  )}

                  {/* Drafts the agent wrote but did not send, because
                      auto_reply is off. A person reviews, edits/re-drafts if
                      needed, and approves or discards each. */}
                  {thread && thread.pending_drafts.length > 0 && (
                    <div className="drawer-panel drawer-panel--attention">
                      <p className="hint">
                        {thread.pending_drafts.length} repl{thread.pending_drafts.length === 1 ? "y" : "ies"} drafted
                        and waiting for your approval — nothing has been sent.
                      </p>
                      {thread.pending_drafts.map((draft) => {
                        const busy = draftBusy === draft.message_id;
                        const redraftingThis = draftRedrafting === draft.message_id;
                        const editingThis = draftEditOpen === draft.message_id;
                        return (
                          <div key={draft.message_id} className="conv-draft">
                            <div className="drawer-section-head">
                              <p className="drawer-subject-line" style={{ margin: 0 }}>{draft.subject}</p>
                              {!editingThis && (
                                <div style={{ display: "flex", gap: 6 }}>
                                  <button
                                    type="button"
                                    className="drawer-section-action"
                                    onClick={() => handleRedraftDraft(draft.message_id)}
                                    disabled={redraftingThis || busy}
                                  >
                                    <Icon name="refresh" size={12} className={redraftingThis ? "icon-spin" : undefined} />
                                    {redraftingThis ? "Re-drafting…" : "Re-draft"}
                                  </button>
                                  <button
                                    type="button"
                                    className="drawer-section-action"
                                    onClick={() => {
                                      setDraftEditOpen(draft.message_id);
                                      setDraftEditInstruction("");
                                      setDraftReviseError(null);
                                    }}
                                    disabled={busy}
                                  >
                                    <Icon name="edit" size={12} />
                                    Edit
                                  </button>
                                </div>
                              )}
                            </div>
                            <div className="quote-box" style={{ whiteSpace: "pre-wrap" }}>{draft.body}</div>
                            {draftError && !editingThis && <p className="error-text">{draftError}</p>}

                            {editingThis && (
                              <div className="edit-draft-box">
                                <p className="hint">
                                  Describe what to change — the existing reply will be edited, not rewritten from scratch.
                                </p>
                                <textarea
                                  className="edit-draft-textarea"
                                  rows={3}
                                  placeholder='e.g. "make it shorter" or "mention the Calendly link"'
                                  value={draftEditInstruction}
                                  onChange={(e) => setDraftEditInstruction(e.target.value)}
                                />
                                {draftReviseError && <p className="error-text">{draftReviseError}</p>}
                                <div className="action-row">
                                  <button
                                    type="button"
                                    className="mint"
                                    onClick={() => handleReviseDraft(draft.message_id)}
                                    disabled={draftRevising || !draftEditInstruction.trim()}
                                  >
                                    {draftRevising ? "Updating…" : "Update reply"}
                                  </button>
                                  <button type="button" onClick={() => setDraftEditOpen(null)} disabled={draftRevising}>
                                    Cancel
                                  </button>
                                </div>
                              </div>
                            )}

                            <div className="action-row">
                              <button
                                type="button"
                                className="mint"
                                disabled={busy || redraftingThis}
                                onClick={() => handleSendDraft(draft.message_id)}
                              >
                                <Icon name="send" size={14} />
                                {busy ? "Sending…" : "Approve & send"}
                              </button>
                              <button
                                type="button"
                                disabled={busy || redraftingThis}
                                onClick={() => handleDiscardDraft(draft.message_id)}
                              >
                                Discard
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {/* A tick already drafts a reply automatically for every
                      new inbound message when the agent is on -- this only
                      shows up when that automatic attempt genuinely failed
                      (an LLM error/timeout) or never ran (the agent was off
                      when the reply arrived), AND the latest inbound message
                      hasn't already been answered by something sent. */}
                  {thread
                    && thread.pending_drafts.length === 0
                    && (() => {
                      const lastInbound = [...thread.messages].reverse().find((m) => m.direction === "inbound");
                      if (!lastInbound) return null;
                      const answered = thread.messages.some(
                        (m) => m.direction === "outbound" && !m.draft_pending
                          && (m.created_at || "") > (lastInbound.created_at || ""),
                      );
                      return answered ? null : lastInbound;
                    })() && (
                    <div className="drawer-panel">
                      <p className="hint">
                        {convSettings?.enabled
                          ? "The automatic draft for this reply didn't come through — try again, or write one now."
                          : "The Conversation Agent is off, so no reply was drafted automatically. Draft one now, or switch the agent on above."}
                      </p>
                      {draftError && <p className="error-text">{draftError}</p>}
                      <div className="action-row">
                        <button type="button" className="mint" onClick={handleDraftReply} disabled={drafting}>
                          <Icon name="sparkle" size={14} />
                          {drafting ? "Drafting…" : "Draft a reply"}
                        </button>
                      </div>
                    </div>
                  )}

                  {convOpen && thread && thread.messages.length > 0 && (
                    <div className="conv-thread">
                      {thread.messages.map((message) => {
                        const hasQuote = message.direction === "inbound" && message.body !== message.clean_body;
                        const expanded = expandedQuotes.has(message.message_id);
                        return (
                          <div
                            key={message.message_id}
                            className={`conv-msg conv-msg--${message.direction}`}
                          >
                            <div className="conv-msg-head">
                              <span className="conv-msg-who">
                                {message.direction === "inbound"
                                  ? message.from_email || "Them"
                                  : "You"}
                              </span>
                              {message.intent && (
                                <span className={`conv-intent conv-intent--${INTENT_TONE[message.intent]}`}>
                                  {INTENT_LABEL[message.intent]}
                                </span>
                              )}
                              {message.draft_pending && <span className="conv-intent conv-intent--amber">Draft</span>}
                              <span className="conv-msg-time">
                                {message.received_at || message.sent_at || message.created_at
                                  ? new Date(
                                      (message.received_at || message.sent_at || message.created_at) as string,
                                    ).toLocaleString()
                                  : ""}
                              </span>
                            </div>
                            {message.subject && <p className="conv-msg-subject">{message.subject}</p>}
                            <div className="conv-msg-body">
                              {expanded ? message.body : message.clean_body}
                            </div>
                            {hasQuote && (
                              <button
                                type="button"
                                className="conv-msg-quote-toggle"
                                onClick={() => toggleQuote(message.message_id)}
                              >
                                {expanded ? "Hide quoted text" : "Show full quote"}
                              </button>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {thread && thread.followup && (
                    <p className="hint" data-testid="followup-progress">
                      Follow-ups sent: {thread.followup.followups_sent}/{thread.followup.followups_total}
                      {" · "}
                      {thread.followup.next_action
                        ? <>Next: {thread.followup.next_action}{thread.followup.next_action_at
                            ? ` on ${fmtUtc(thread.followup.next_action_at)}` : ""}</>
                        : <>No further action ({thread.followup.next_action_reason || "done"})</>}
                      {thread.followup.attempts.some((a) => a.status === "failed") && (
                        <span className="error-text">
                          {" "}· send failed: {thread.followup.attempts.find((a) => a.status === "failed")?.error}
                        </span>
                      )}
                      {thread.followup.attempts.some((a) => a.status === "claimed") &&
                        " · a follow-up may be in an unknown state — check the sent mail before retrying"}
                    </p>
                  )}

                  {/* The original outreach email, collapsed by default here
                      -- it's the conversation's starting context, not what
                      needs attention right now, so it reads below the
                      replies instead of above them. */}
                  <button
                    type="button"
                    className="drawer-section-action"
                    style={{ marginBottom: 10 }}
                    onClick={() => setOriginalMessageOpen((v) => !v)}
                  >
                    <Icon name={originalMessageOpen ? "close" : "mail"} size={12} />
                    {originalMessageOpen ? "Hide original message" : "Show original message"}
                  </button>
                  {originalMessageOpen && originalMessageBlock}

                  <h3 className="drawer-section-title">Advance stage</h3>
                  <div className="drawer-panel">
                    <p className="hint">
                      {selected.stage === "bounced"
                        ? "This email bounced as undeliverable, so no follow-up is sent. Fix the address (Change recipient / Manage contacts), then move the card back into the pipeline to try again."
                        : convSettings?.enabled
                        ? "The Conversation Agent moves these automatically as replies come in — you can always override it here."
                        : "The Conversation Agent is off, so these are yours to set — here, or by dragging the card on the board."}
                    </p>
                    <div className="action-row">
                      {MANUAL_STAGES.map((stage) => (
                        <button
                          key={stage}
                          type="button"
                          disabled={selected.stage === stage}
                          onClick={() => advanceStage(selected, stage)}
                        >
                          {STAGE_LABEL[stage]}
                        </button>
                      ))}
                    </div>
                  </div>
                </>
              )}

              {selected.stage === "failed" && (
                <>
                  <h3 className="drawer-section-title">Advance stage</h3>
                  <div className="drawer-panel">
                    <p className="hint">This send failed. Set a stage manually if you followed up another way.</p>
                    <div className="action-row">
                      {MANUAL_STAGES.map((stage) => (
                        <button
                          key={stage}
                          type="button"
                          disabled={selected.stage === stage}
                          onClick={() => advanceStage(selected, stage)}
                        >
                          {STAGE_LABEL[stage]}
                        </button>
                      ))}
                    </div>
                  </div>
                </>
              )}

              <h3 className="drawer-section-title">Danger zone</h3>
              <div className="drawer-panel drawer-panel--danger">
                <button type="button" className="danger" onClick={() => setConfirmDeleteItem(true)} disabled={deletingItem}>
                  <Icon name="trash" size={14} />
                  {deletingItem ? "Removing…" : "Remove from campaign"}
                </button>
              </div>
            </div>
          </div>
        );
      })()}

      {addProspectsOpen && (
        <AddProspectsModal
          campaignId={campaignId}
          campaignName={displayName || campaignId}
          onClose={() => setAddProspectsOpen(false)}
          onAdded={handleProspectsAdded}
        />
      )}

      {addingContactFor && (
        <AddContactModal
          item={addingContactFor}
          companyName={prospectByDomain.get(addingContactFor.research_domain)?.name || addingContactFor.research_domain}
          onClose={() => setAddingContactFor(null)}
          onSaved={handleManualContactSaved}
        />
      )}

      {managingContactsFor && (
        <ContactManagerModal
          domain={managingContactsFor.research_domain}
          companyName={prospectByDomain.get(managingContactsFor.research_domain)?.name || managingContactsFor.research_domain}
          item={managingContactsFor}
          onClose={() => setManagingContactsFor(null)}
          onRecipientChanged={(result) => {
            if ("changed" in result) handleRecipientChanged(result);
            else handleManualContactSaved(result);
            // the dialog keeps working on the card as it now stands
            setManagingContactsFor((cur) => (cur ? { ...cur, to_email: result.to_email ?? cur.to_email } : cur));
          }}
          onContactsChanged={() => { invalidate("prospects"); invalidate(`campaign-items:${campaignId}`); }}
        />
      )}

      {changingRecipient && selected && (
        <ChangeRecipientModal
          item={selected}
          researchRunId={campaign?.research_run_id ?? null}
          onClose={() => setChangingRecipient(false)}
          onChanged={handleRecipientChanged}
        />
      )}

      {confirmDeleteItem && selected && (
        <ConfirmModal
          title="Remove prospect?"
          message={`Remove ${prospectByDomain.get(selected.research_domain)?.name || selected.research_domain} from this campaign? This cannot be undone.`}
          danger
          confirmLabel="Remove"
          onConfirm={handleDeleteItem}
          onCancel={() => setConfirmDeleteItem(false)}
        />
      )}

      {campaignScheduleOpen && (
        <div className="drawer-overlay" onClick={() => setCampaignScheduleOpen(false)}>
          <div className="confirm-modal" onClick={(e) => e.stopPropagation()}>
            <h3>Schedule campaign</h3>
            <p className="hint">
              Sends the {pendingItems.length} approved email{pendingItems.length === 1 ? "" : "s"} automatically at
              the chosen time (your local time). Cards still in Manual Review are not scheduled.
            </p>
            <div className="field-row">
              <div className="field-group">
                <input
                  type="datetime-local"
                  value={campaignScheduleValue}
                  onChange={(e) => setCampaignScheduleValue(e.target.value)}
                />
              </div>
            </div>
            <div className="action-row">
              <button
                type="button"
                className="mint"
                onClick={handleScheduleCampaign}
                disabled={campaignScheduling || pendingItems.length === 0}
              >
                <Icon name="clock" size={14} />
                {campaignScheduling ? "Saving…" : "Set schedule"}
              </button>
              <button type="button" onClick={() => setCampaignScheduleOpen(false)} disabled={campaignScheduling}>
                Cancel
              </button>
            </div>
          </div>
        </div>
      )}

      {renameOpen && (
        <div className="drawer-overlay" onClick={() => setRenameOpen(false)}>
          <div className="confirm-modal" onClick={(e) => e.stopPropagation()}>
            <h3>Rename campaign</h3>
            <div className="field-row">
              <div className="field-group">
                <input
                  type="text"
                  autoFocus
                  value={renameValue}
                  onChange={(e) => setRenameValue(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") handleRename();
                  }}
                  placeholder="Campaign name"
                />
              </div>
            </div>
            {renameError && <p className="error-text">{renameError}</p>}
            <div className="action-row">
              <button
                type="button"
                className="mint"
                onClick={handleRename}
                disabled={renaming || !renameValue.trim()}
              >
                <Icon name="check" size={14} />
                {renaming ? "Saving…" : "Save"}
              </button>
              <button type="button" onClick={() => setRenameOpen(false)} disabled={renaming}>
                Cancel
              </button>
            </div>
          </div>
        </div>
      )}

      {activeJob && busy && <RunOverlay job={activeJob} />}

      {confirmDelete && (
        <ConfirmModal
          title="Delete campaign?"
          message={`Delete campaign "${displayName || campaignId}" and all its items? This cannot be undone.`}
          danger
          confirmLabel="Delete"
          onConfirm={confirmDeleteCampaign}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
    </>
  );
}
