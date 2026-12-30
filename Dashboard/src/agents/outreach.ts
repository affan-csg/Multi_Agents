/** Typed client for the Outreach Agent's API (Outreach_Agent/src/outreach/api.py).
 *  Same conventions as research.ts: one module per agent, talking only to
 *  that agent's own HTTP API. */

import { agentBaseUrl } from "./registry";
import { withToken } from "../auth";
import type {
  CompanyResearchAssessment, DatabaseUsage, UsageSummary, UsageLogPage, UsageGroupBy,
} from "./research";

const BASE = agentBaseUrl("outreach");

export type Stage =
  | "needs_review" | "pending" | "sent" | "waiting" | "replied" | "booked" | "not_interested"
  | "bounced" | "failed";

// needs_review sits before pending: every new item lands there, and only a person's
// approval (Outreach_Agent's api.approve_item) moves it to pending. Editing an approved
// (pending) email sends it back to needs_review to be approved again.
//
// 'not_interested' (labeled "Failed" in this UI) is the Conversation Agent's
// terminal rejection outcome, placed after 'booked'. It is a DIFFERENT
// concept from 'failed' below, which is the Outreach Agent's send-error
// stage (SMTP/delivery failure) -- see models.py's Stage comment on the
// backend for the full rationale. 'failed' (send errors) is intentionally
// left out of this UI-facing order -- see AGENT_OWNED_STAGES below.
//
// 'bounced' is a THIRD, distinct delivery outcome: our server sent the email
// but the destination rejected it as undeliverable (a dead address, a full
// mailbox). It is the Conversation Agent's terminal delivery-failure stage,
// shown as its own "Bounced" board column after "Failed (not interested)".
// Unlike 'failed' (send errors), it IS shown on the board, because a bounce
// is something a person acts on (fix the address and re-open the card).
/** The viewer's offset in minutes east of UTC: the usage panel's days are local days. */
const tzOffset = () => String(-new Date().getTimezoneOffset());

export const STAGE_ORDER: Stage[] = ["needs_review", "pending", "sent", "waiting", "replied", "booked", "not_interested", "bounced"];

// Stages the Outreach Agent sets on its own (pending -> sent, or -> failed on
// a send error; pending -> needs_review when an approved email is edited). Never
// needs_review -> pending: that is a person's approval.
export const AGENT_OWNED_STAGES: Stage[] = ["needs_review", "pending", "sent", "failed"];

// Stages after Sent. Owned by the Conversation Agent when it is switched on
// for the campaign, and by a person otherwise -- drag-and-drop stays enabled
// either way, and a person's move always overrides the agent's.
//
// not_interested is included here (unlike the Outreach Agent's own 'failed')
// so a person can manually mark a rejection, or re-open a misclassified one
// back to Waiting/Replied/Booked -- see api.set_item_stage, which is not
// bound by CONVERSATION_TRANSITIONS and always allows a manual override.
export const MANUAL_STAGES: Array<"waiting" | "replied" | "booked" | "not_interested" | "bounced"> =
  ["waiting", "replied", "booked", "not_interested", "bounced"];
export const CONVERSATION_STAGES: Stage[] = ["sent", "waiting", "replied", "booked", "not_interested", "bounced"];

import { exportErrorMessage } from "../campaignExport";
import type { DraftFailure, HoldReason, RecipientStatus } from "../recipientHold";
import type { DraftQuality } from "../draftQuality";

/** A Tier A/B company left out of an import or campaign because Hunter found
 *  no contact for it -- see Outreach_Agent's ingest.create_campaign_from_prospects
 *  and research_client.qualified_prospects. Score/tier are untouched by this;
 *  it's purely a "nobody to email yet" exclusion. */
export interface ExcludedProspect {
  domain: string;
  name: string;
  tier: string | null;
}

export interface ImportedProspect {
  research_domain: string;
  research_run_id: string | null;
  /** Every research run that has ever imported this domain, not just the
   *  most recent one (`research_run_id` above) -- this is what
   *  GET /prospects?run_id=... filters membership on server-side, so a
   *  prospect stays visible under an older run's filtered view even after a
   *  later rerun (which always gets a brand-new run_id -- the Research
   *  Agent has no "resume this run" path) refreshed its data under a new
   *  run. The frontend doesn't need to filter on this directly today (the
   *  backend already scopes the response to `run_id`), it's just part of
   *  the wire shape now. */
  research_run_ids: string[];
  name: string | null;
  tier: string | null;
  score: number | null;
  industry: string | null;
  region: string | null;
  description: string | null;
  pain_summary: string | null;
  recommended_angle: string | null;
  open_reqs: Array<Record<string, unknown>>;
  /** 'confirmed' | 'unknown' | null -- whether `open_reqs` being empty means
   *  Research actually read this company's job board/careers page and found
   *  nothing (confirmed), or every discovery method failed and the real
   *  count is simply unknown (see Research_Agent's models.HiringSignal).
   *  Never read an empty `open_reqs` as "not hiring" when this is
   *  'unknown'. */
  hiring_signal: "confirmed" | "none" | "unknown" | null;
  /** True when the Research Agent's last qualification attempt for this
   *  domain failed and nothing has succeeded since (see Research_Agent's
   *  qualification_attempts table). Distinguishes "qualification failed,
   *  retry in Research" from "never attempted" -- both used to render
   *  identically as pain_summary === null. Refreshed only on re-import;
   *  Outreach never calls Research's qualify endpoints itself. */
  qualification_failed: boolean;
  contact_email: string | null;
  contact_name: string | null;
  contact_position: string | null;
  contact_linkedin_url: string | null;
  imported_at: string | null;
  raw_prospect?: Record<string, unknown> & {
    research_assessment?: CompanyResearchAssessment | null;
  };
}

export interface Campaign {
  campaign_id: string;
  name: string | null;
  research_run_id: string | null;
  channel: string;
  selection: Record<string, unknown>;
  created_at: string | null;
  notes: string | null;
  /** Companies the campaign holds now (the campaigns list only; absent on an older server). */
  item_count?: number;
}

export interface OutreachItem {
  item_id: string;
  campaign_id: string;
  research_domain: string;
  stage: Stage;
  channel: string;
  subject: string | null;
  body: string | null;
  personalized_from: string | null;
  to_email: string | null;
  /** Unsent items only, worked out by the server on each read: who Send would
   *  write to (null when nobody has a usable address), how sure that address is,
   *  and every reason a held item is held. */
  recipient?: string | null;
  recipient_status?: RecipientStatus;
  /** Hunter's own word for that address: valid, accept_all, unknown, invalid ... (null when none). */
  verification?: string | null;
  /** The address is unconfirmed and a person approved this exact address. */
  recipient_approved?: boolean;
  /** A pending item Send would hold back and return to review. */
  send_blocked?: boolean;
  hold_reasons?: HoldReason[];
  /** Why this draft is the generic template (no key, quota, auth, outage, no research ...); only on an unsent
   *  item still on the template. Informational: it changes no stage and approves nothing. */
  draft_failure?: DraftFailure | null;
  /** The automatic quality check of this draft (unsent items). Information only: it holds, approves and sends nothing. */
  draft_quality?: DraftQuality | null;
  /** Who the draft is addressed to, and whether their role fits a recruiting partnership. */
  recipient_name?: string | null;
  recipient_position?: string | null;
  /** false = a known role with no part in recruiting (benefits, payroll ...); null = nobody / role unknown. */
  recipient_suitable?: boolean | null;
  recipient_why?: string | null;
  /** A person chose this recipient with Change recipient; a refresh from Research never undoes it. */
  recipient_chosen_by_person?: boolean;
  provider_message_id: string | null;
  error: string | null;
  scheduled_at: string | null;
  created_at: string | null;
  sent_at: string | null;
  stage_updated_at: string | null;
}

/** One stored contact of a company, as offered by Change recipient (best fit first). */
export interface ItemContact {
  name: string | null;
  first_name: string | null;
  position: string | null;
  email: string;
  /** Hunter's own word for the address: valid, accept_all, unknown, invalid, disposable ... (null = none). */
  verification: string | null;
  linkedin_url: string | null;
  seniority: string | null;
  department: string | null;
  confidence: number | null;
  /** Where the contact came from (hunter, hunter_email_finder ...). */
  source: string;
  found_at: string | null;
  /** The address can be written to at all (not invalid or disposable). */
  usable: boolean;
  /** Hunter confirmed the address, so it needs no person's approval to be sent. */
  send_ready: boolean;
  relevance: number;
  category: string;
  /** The role fits a recruiting partnership. */
  suitable: boolean;
  /** Why the person ranks where they do, and what is known about the address. */
  why: string;
  recommended: boolean;
  /** Who this campaign's email is written to (only when asked for with an item). */
  current: boolean;
  /** A person typed this contact in (never verified), as opposed to one Research found. */
  manual?: boolean;
  /** Where the person says the contact came from, and their notes. */
  source_detail?: string | null;
  notes?: string | null;
  added_at?: string | null;
  added_by?: string | null;
  /** The company's default contact (what the Prospects page shows). */
  default?: boolean;
}

/** One change of the company's contacts or of who was chosen, kept for good (newest first). */
export interface ContactHistoryEntry {
  at: string;
  by: string;
  /** contact_added | default_changed | recipient_changed | recipient_chosen */
  kind: string;
  email?: string;
  previous_email?: string;
  item_id?: string;
  campaign_id?: string;
}

/** The company's contact manager: everyone it holds, the company default, and (with an item) who that campaign's
 *  email is written to. */
export interface ItemContacts {
  item_id: string | null;
  domain: string;
  name?: string | null;
  stage: Stage | null;
  research_run_id: string | null;
  default_email?: string | null;
  current_email: string | null;
  recommended_email: string | null;
  can_change: boolean;
  chosen_by_person: boolean;
  /** At least one usable contact is suitable for recruiting. False = the company needs contact discovery. */
  any_suitable: boolean;
  contacts: ItemContact[];
  history?: ContactHistoryEntry[];
}

/** What Change recipient answers: the item as it now stands (never sent, never pending). */
export type RecipientChangeResult = Partial<OutreachItem> & {
  changed: boolean;
  item_id: string;
  previous_recipient?: string | null;
  greeting_updated: boolean;
  to_email?: string | null;
};

/** A contact a person typed in for a company, and optionally the email written by hand. */
export interface ManualContactInput {
  name?: string;
  position?: string;
  email?: string;
  linkedin_url?: string;
  /** Where the contact came from, and notes, both said by the person. */
  source_detail?: string;
  notes?: string;
  subject?: string;
  body?: string;
  /** Omitted: the contact becomes the recipient only when the item has none yet. */
  select?: boolean;
}

/** A contact added to the company itself, with no campaign involved. */
export interface CompanyContactInput {
  name: string;
  position: string;
  email: string;
  linkedin_url?: string;
  source_detail?: string;
  notes?: string;
  /** Also make it the company's default contact. */
  make_default?: boolean;
}

export interface CompanyContactResult {
  domain: string;
  added: boolean;
  /** "research" or "manual": the address was already held, so nothing new was added. */
  duplicate_of: string | null;
  /** Another contact with the same LinkedIn profile (allowed, but worth a look). */
  similar_to: string | null;
  email: string;
  unverified: boolean;
  default: boolean;
  domain_match: boolean;
}

/** What "Add contact & write email" answers: the card as it now stands. The contact is always unverified; the
 *  card is never pending and nothing is sent. */
export type ManualContactResult = Partial<OutreachItem> & Partial<DraftEditOutcome> & {
  item_id: string;
  added?: boolean;
  duplicate_of?: string | null;
  similar_to?: string | null;
  selected?: boolean;
  unverified?: boolean;
  /** false when the address is on another domain than the company's (worth a second look; not an error). */
  domain_match?: boolean;
};

export interface MessagePreview {
  subject: string;
  body: string;
  personalized_from: string;
  /** Present on a redraft/preview: why the draft is the template, or null when the model wrote it. */
  draft_failure?: DraftFailure | null;
  /** A failed redraft left the previous subject and body exactly as they were (only the reason is new). */
  kept_existing_draft?: boolean;
  /** The automatic quality check of the text shown. */
  draft_quality?: DraftQuality | null;
  /** Revise only: false when the change was NOT applied (it would have added a claim the research or the approved
   *  CSG positioning does not support); the text is then unchanged and `note` says why. */
  applied?: boolean;
  /** Revise only: what could not be done as asked, in the reviewer's words. */
  note?: string;
}

/** What the server says about the card right after a draft changed (revise, save, re-check): where it is
 *  now, whether the message is personalized, and what else still holds it. An edit never moves a card:
 *  `promoted` is always false (a person's approval is the only way to Pending). */
export interface DraftEditOutcome {
  stage: Stage;
  promoted: boolean;
  /** An approved (Pending) email was edited, so it went back to Needs review and must be approved again. */
  returned_to_review?: boolean;
  /** resolved | unresolved | not_applicable (the card was not held for personalization). */
  personalization: "resolved" | "unresolved" | "not_applicable";
  problems: string[];
  /** Said to a person, in the same order as `problems`. */
  problem_messages: string[];
  /** Other reasons it stays in review even though the message is fine. */
  still_held_for: string[];
  to_email?: string | null;
  recipient?: string | null;
  recipient_status?: RecipientStatus;
  verification?: string | null;
  recipient_approved?: boolean;
  send_blocked?: boolean;
  hold_reasons?: HoldReason[];
  draft_quality?: DraftQuality | null;
}

export interface OutreachAnalytics {
  campaign_id: string;
  campaign_count: number;
  total_items: number;
  sent_total: number;
  reply_rate: number;
  booking_rate: number;
  /** Share of sent items that ended in a clear rejection (the terminal
   *  not_interested stage, "Failed" in this UI). A negative campaign-outcome
   *  metric alongside booking_rate -- reply_rate still counts a rejection as
   *  "replied", same convention the Learning/Optimization agents use. */
  failure_rate: number;
  /** Share of sent items whose delivery bounced (the terminal `bounced`
   *  stage) -- a delivery-health metric, distinct from failure_rate (a
   *  prospect declined) and failed_count (our server never accepted it). */
  bounce_rate: number;
  stage_funnel: Array<{ stage: Stage; count: number }>;
  /** Outreach Agent send-error count (SMTP/delivery failure) -- distinct
   *  from not_interested_count below; see the Stage comment in outreach.ts. */
  failed_count: number;
  not_interested_count: number;
  /** Deliveries that bounced (sent, then rejected as undeliverable). */
  bounced_count: number;
  needs_review_count: number;
  tiers: Array<{ tier: string; count: number }>;
  industries: Array<{ industry: string; count: number }>;
  personalized_from: Array<{ source: string; count: number }>;
  sends_over_time: Array<{ date: string; count: number }>;
  channels: Array<{ channel: string; count: number }>;
}

export interface OutreachEvent {
  event_id: string;
  item_id: string;
  event_type: string;
  from_stage: string | null;
  to_stage: string | null;
  /** 'system' (Outreach Agent) | 'user' (a person) | 'conversation_agent'
   *  (Agent 3). Every stage change records which of the three moved it. */
  actor: string;
  detail: Record<string, unknown>;
  created_at: string | null;
}

// --- Conversation Agent (Agent 3) -------------------------------------------
// Owns sent -> waiting -> replied -> booked, per campaign, and only while
// switched on. See Outreach_Agent/src/outreach/conversation/.

/** What an inbound reply was judged to mean. `out_of_office` and `bounce`
 *  are deliberately not replies -- mail arrived but no human answered, so
 *  they never advance a card. */
export type ReplyIntent =
  | "interested" | "booked" | "not_interested"
  | "out_of_office" | "bounce" | "unclear";

export interface ConversationSettings {
  campaign_id: string;
  /** Master switch. Off means the agent does nothing at all for this
   *  campaign -- no reply detection, no card moves, no sends. */
  enabled: boolean;
  /** Independent of `enabled`. With the agent on and this off, replies are
   *  detected, classified, cards move and drafts are written -- but nothing
   *  is emailed without a person approving it. */
  auto_reply: boolean;
  /** Days of silence (from the original send) before Sent moves to Waiting. */
  followup_after_days: number;
  max_followups: number;
  /** Days since the original send at which follow-up #1, #2, ... are due. */
  followup_days: number[];
  /** Day an unanswered card (after its last follow-up was sent) moves to the
   *  terminal Failed / No Response state. */
  no_response_after_days: number;
  updated_at: string | null;
}

/** Where one item is on the follow-up schedule (GET /items/{id}/conversation). */
export interface FollowupProgress {
  followups_sent: number;
  followups_total: number;
  /** e.g. "Follow-up #2"; null when nothing further is scheduled. */
  next_action: string | null;
  /** UTC ISO timestamp the next action is due. */
  next_action_at: string | null;
  next_action_reason: string;
  attempts: Array<{ followup_number: number; status: string; error: string | null }>;
}

/** Polling status (GET /automation/status). All times are UTC ISO strings. */
export interface AutomationStatus {
  job: string;
  interval_minutes: number;
  /** Automatic Sync toggle (persisted); off stops scheduled cycles only. */
  enabled: boolean;
  min_interval_minutes: number;
  max_interval_minutes: number;
  /** Whether the server process was started with AUTO_SYNC_ENABLED=true. */
  scheduler_enabled: boolean;
  running: boolean;
  due: boolean;
  last_started_at: string | null;
  last_success_at: string | null;
  next_run_at: string | null;
  last_inbox_success_at: string | null;
  last_calendly_success_at: string | null;
  last_error: string | null;
  consecutive_failures: number;
  now: string;
}

export interface ConversationMessage {
  message_id: string;
  item_id: string;
  direction: "inbound" | "outbound";
  provider_message_id: string | null;
  in_reply_to: string | null;
  subject: string | null;
  body: string | null;
  from_email: string | null;
  to_email: string | null;
  intent: ReplyIntent | null;
  /** True on a reply the agent composed but did not send (auto_reply off) --
   *  it is waiting for a person to approve or discard it. */
  draft_pending: boolean;
  /** `body` with the quoted original stripped, computed server-side (the
   *  same stripping the classifier itself judges from) -- what the drawer
   *  should show by default. `body` is untouched and always the full
   *  original, one click away behind "Show full quote". Equal to `body` on
   *  an outbound message, which never carries a quoted original. */
  clean_body: string;
  sent_at: string | null;
  received_at: string | null;
  created_at: string | null;
}

export interface ItemConversation {
  item_id: string;
  stage: Stage;
  followup_count: number;
  last_inbound_at: string | null;
  enabled: boolean;
  auto_reply: boolean;
  followup: FollowupProgress;
  messages: ConversationMessage[];
  pending_drafts: ConversationMessage[];
}

/** What one "Check replies" run did. Every counter is something that
 *  actually happened, so an all-zero result means a genuine no-op. */
export interface TickResult {
  campaign_id: string;
  enabled: boolean;
  fetched: number;
  matched: number;
  new_inbound: number;
  duplicates: number;
  unmatched: number;
  classified: Record<string, number>;
  advanced: number;
  replies_sent: number;
  replies_drafted: number;
  followups_sent: number;
  followups_drafted: number;
  followups_failed: number;
  moved_to_waiting: number;
  moved_to_no_response: number;
  skipped_locked: number;
  errors: Record<string, string>;
  message: string | null;
}

// One prospect currently in the Booked stage -- Bookings page. See the
// Outreach Agent's GET /bookings.
export interface BookingEntry {
  /** Null for a real Calendly booking that never matched a pipeline item
   *  (see `matched` below) -- it still appears, it just has no item/campaign
   *  to open. */
  item_id: string | null;
  campaign_id: string | null;
  campaign_name: string | null;
  research_domain: string | null;
  company_name: string | null;
  contact_name: string | null;
  contact_email: string | null;
  contact_position: string | null;
  industry: string | null;
  sent_at: string | null;
  /** When the card actually moved to Booked, from outreach_events -- null
   *  only for a booking made before this endpoint existed. */
  booked_at: string | null;
  booked_detail: Record<string, unknown>;
  /** 'conversation_agent' | 'user' | 'calendly' | null -- who moved the card
   *  ('calendly' is the real API sync/webhook integration; see
   *  calendly/sync.py's ACTOR). */
  booked_by: string | null;
  /** The specific booking's own join/meeting link when a real Calendly
   *  event is matched (see meeting_starts_at etc below); otherwise the
   *  account's shared Calendly scheduling page from config/CALENDLY_URL,
   *  same link on every such row; null if neither is available. */
  calendly_url: string | null;
  /** Real per-booking data from the Calendly API/webhook integration --
   *  null on a booking with no matched calendly_events row (the classifier-
   *  only path, or the integration not configured). */
  meeting_starts_at: string | null;
  meeting_ends_at: string | null;
  /** 'active' | 'canceled' | null */
  meeting_status: string | null;
  /** 'sync' | 'webhook' | null -- which Calendly integration path reported
   *  this booking, null if none did. */
  booking_source: string | null;
  /** Calendly's own resource URI for the matched calendly_events row, or
   *  null if none is matched -- the key calendlyApi.cancel() needs to
   *  cancel this specific booking. */
  event_uri: string | null;
  /** Set via calendlyApi.markNoShow/unmarkNoShow -- independent of
   *  meeting_status (which stays 'active'/'canceled'); only meaningful once
   *  the meeting's start time has passed. */
  no_show: boolean;
  /** False only for a real Calendly booking with no matching pipeline item
   *  (item_id is then also null). True for every classifier/manual booking
   *  and every matched Calendly booking. */
  matched: boolean;
}

// Query params for the filtered/sorted Bookings variant (calendlyApi's
// companion on GET /bookings) -- see api.py's list_bookings. All optional;
// omitting page/page_size (this type has neither) keeps the response a flat
// array, same as the zero-arg listBookings() below.
export interface BookingsQuery {
  status?: "active" | "canceled";
  dateFrom?: string;
  dateTo?: string;
  search?: string;
  sort?: "booked_at" | "meeting_starts_at";
  order?: "asc" | "desc";
}

export interface ConversationSettingsUpdate {
  enabled?: boolean;
  auto_reply?: boolean;
  followup_after_days?: number;
  max_followups?: number;
  followup_days?: number[];
  no_response_after_days?: number;
}

export interface JobSnapshot {
  job_id: string;
  kind: "import" | "send";
  campaign_id: string | null;
  status: "pending" | "running" | "done" | "error";
  done: number;
  total: number;
  current_domain: string | null;
  result: Record<string, unknown> | null;
  error: string | null;
}

export interface ImportRequest {
  run_id: string;
  tiers?: string[];
  min_score?: number | null;
  limit?: number | null;
  /** The campaign the imported companies belong to: each eligible one also gets a Manual Review card in it. Omitted,
   *  the import only fills the prospect cache. A person always names it; nothing is assigned by guess. */
  campaign_id?: string | null;
}

export interface OtherCampaignCard {
  campaign_id: string;
  campaign_name: string;
  stage: string;
  /** That campaign already reached the company (sent, answered, booked, declined, waiting). */
  engaged: boolean;
}

/** One company in an add-prospects report. */
export interface AddProspectsRow {
  domain: string;
  name: string;
  stage?: string;
  item_id?: string;
  campaign_id?: string;
  campaign_name?: string;
  /** The company's cards in OTHER campaigns (a company may be in several; each card has its own recipient). */
  other_campaigns?: OtherCampaignCard[];
  reason?: "not_advanced" | "tier_not_qualified";
  message?: string;
  to_email?: string | null;
}

/** What putting cached prospects into a campaign did, company by company. Nothing here is ever approved or sent. */
export interface AddProspectsReport {
  campaign_id: string;
  campaign_name: string;
  added: AddProspectsRow[];
  /** Added companies that have no recipient yet ("Contact needed"). */
  awaiting_contact: string[];
  /** The campaign already had a card for these: left exactly as they were. */
  already_in_campaign: AddProspectsRow[];
  /** Another campaign already contacted these: held back unless the person confirms (`confirm_engaged`). */
  engaged_elsewhere: AddProspectsRow[];
  not_eligible: AddProspectsRow[];
  /** Named, but not in the prospect cache. */
  not_imported: AddProspectsRow[];
}

export type AddableStatus = "addable" | "already_in_campaign" | "not_eligible";

/** Every cached prospect sorted by what adding it to one campaign would do (read only). */
export interface AddableProspects {
  campaign_id: string;
  campaign_name: string;
  prospects: Array<{
    domain: string; name: string; status: AddableStatus; tier?: string | null; score?: number | null;
    contact_email?: string | null; region?: string | null;
    stage?: string; reason?: string; message?: string;
    other_campaigns?: OtherCampaignCard[]; engaged_elsewhere?: boolean;
  }>;
}

/** The result of an import job (`JobSnapshot.result`). */
export interface ImportJobResult {
  imported?: number;
  domains?: string[];
  excluded_no_contact?: ExcludedProspect[];
  blocked_outside_top_n?: { domain: string }[];
  /** Selected companies whose Research detail could not be fetched (a timeout or error) even after
   *  retries. NOT imported and NOT silently dropped: re-run the import to bring them in once Research
   *  answers. The import itself still succeeds -- one slow company never fails the batch. */
  fetch_failed?: { domain: string; name?: string; tier?: string | null; error?: string; retryable?: boolean }[];
  campaign_id?: string | null;
  /** Present when the import was started with a campaign. */
  campaign?: AddProspectsReport;
  /** Adding to the campaign failed after the import succeeded: the prospects are cached; add them from the campaign. */
  campaign_error?: string;
}

/** Whether the CSG positioning guide loads (`GET /positioning/status`). */
export interface PositioningStatus {
  ok: boolean;
  error: string | null;
  confirmed_claims: number;
  claims: number;
}

export interface CampaignCreateRequest {
  name?: string | null;
  research_run_id?: string | null;
  limit?: number | null;
  tiers?: string[] | null;
  /** An existing campaign of the same run: only companies not yet in any
   *  campaign are added to it. */
  campaign_id?: string | null;
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status} ${res.statusText}: ${body}`);
  }
  return res.json();
}

/** What a delete would remove for one company in Outreach (GET /prospects/{domain}/delete-plan). */
export interface ProspectDeletePlan {
  domain: string;
  found: boolean;
  name: string | null;
  items: number;
  items_by_stage: Record<string, number>;
  /** Items already sent or answered: their conversation history goes with them. */
  engaged_items: number;
  campaigns: Array<{ campaign_id: string; name: string; items_removed: number; items_left: number }>;
  drafts: number;
  messages: number;
  events: number;
  /** Calendly bookings: kept, only un-linked. */
  bookings_kept: number;
}

export interface ProspectDeleteResult {
  status: string;
  domain: string;
  found: boolean;
  prospects_removed: number;
  items_removed: number;
  engaged_items_removed: number;
  campaigns_touched: string[];
  events_removed: number;
  messages_removed: number;
  drafts_removed: number;
  followups_removed: number;
}

export const outreachApi = {
  baseUrl: BASE,

  researchRuns: () => req<Array<{ run_id: string; label: string | null }>>("/research/runs"),

  startImport: (body: ImportRequest) =>
    req<{ job_id: string }>("/import", { method: "POST", body: JSON.stringify(body) }),

  /** The Prospects table's rows. `raw_prospect` holds only the hand-off
   *  decision and `research_assessment`, never the whole research record. */
  listProspects: (runId?: string) =>
    req<ImportedProspect[]>(`/prospects${runId ? `?run_id=${encodeURIComponent(runId)}` : ""}`),

  /** The same rows without the research assessment: all a campaign board
   *  shows, and a fraction of the size. */
  listProspectCards: () => req<ImportedProspect[]>("/prospects?assessment=false"),

  /** How many prospects there are, for a badge or a tile. */
  countProspects: (runId?: string) =>
    req<{ count: number }>(`/prospects/count${runId ? `?run_id=${encodeURIComponent(runId)}` : ""}`)
      .then((r) => r.count),

  databaseUsage: () => req<DatabaseUsage>("/db-usage"),

  /** AI (Gemini) token/cost usage for the Outreach agent -- same shape as
   *  Research's so the AI Usage panel reads both agents identically. */
  getUsage: (
    opts: { hours?: number; since?: string; until?: string; groupBy?: UsageGroupBy; runId?: string } = {},
  ) => {
    const params = new URLSearchParams();
    if (opts.since) params.set("since", opts.since);
    else if (opts.hours !== undefined) params.set("hours", String(opts.hours));
    if (opts.until) params.set("until", opts.until);
    if (opts.groupBy) params.set("group_by", opts.groupBy);
    if (opts.runId) params.set("run_id", opts.runId);
    params.set("tz_offset", tzOffset());
    const qs = params.toString();
    return req<UsageSummary>(`/settings/usage${qs ? `?${qs}` : ""}`);
  },

  getUsageLog: (
    opts: {
      hours?: number; since?: string; until?: string; beforeId?: number; limit?: number;
      provider?: string; agent?: string; stage?: string; model?: string;
      domain?: string; runId?: string; campaignId?: string; success?: boolean;
    } = {},
  ) => {
    const p = new URLSearchParams();
    if (opts.since) p.set("since", opts.since);
    if (opts.until) p.set("until", opts.until);
    if (opts.beforeId !== undefined) p.set("before_id", String(opts.beforeId));
    if (opts.limit !== undefined) p.set("limit", String(opts.limit));
    for (const [k, v] of Object.entries({
      provider: opts.provider, agent: opts.agent, stage: opts.stage, model: opts.model,
      domain: opts.domain, run_id: opts.runId, campaign_id: opts.campaignId,
    })) if (v) p.set(k, v);
    if (opts.success !== undefined) p.set("success", String(opts.success));
    const qs = p.toString();
    return req<UsageLogPage>(`/settings/usage/log${qs ? `?${qs}` : ""}`);
  },

  usageExportUrl: (opts: {
    format: "csv" | "xlsx"; kind?: "log" | "summary"; hours?: number; since?: string;
    until?: string; groupBy?: UsageGroupBy; provider?: string; agent?: string;
    stage?: string; model?: string; domain?: string; runId?: string; campaignId?: string; success?: boolean;
  }) => {
    const p = new URLSearchParams({ format: opts.format, kind: opts.kind ?? "log" });
    if (opts.since) p.set("since", opts.since);
    else if (opts.hours !== undefined) p.set("hours", String(opts.hours));
    if (opts.until) p.set("until", opts.until);
    if (opts.groupBy) p.set("group_by", opts.groupBy);
    p.set("tz_offset", tzOffset());
    for (const [k, v] of Object.entries({
      provider: opts.provider, agent: opts.agent, stage: opts.stage, model: opts.model,
      domain: opts.domain, run_id: opts.runId, campaign_id: opts.campaignId,
    })) if (v) p.set(k, v);
    if (opts.success !== undefined) p.set("success", String(opts.success));
    return withToken(`${BASE}/settings/usage/export?${p.toString()}`);
  },

  // Same cascade the Research Agent triggers on its own when a run is
  // deleted (see Research_Agent's api.delete_run / WORKFLOW.md "Deleting a
  // run") -- exposed here too so a person can clear out a run's imported
  // prospects (and any campaign/items built from them) from this side,
  // without having to go delete the research run itself to trigger it.
  deleteProspectsByRun: (runId: string) =>
    req<{ status: string; campaigns_removed: number; items_removed: number; prospects_removed: number }>(
      `/research/runs/${encodeURIComponent(runId)}`,
      { method: "DELETE" },
    ),

  /** What deleting this prospect would remove (items, drafts, conversation, audit rows), counted. Reads only. */
  prospectDeletePlan: (domain: string) =>
    req<ProspectDeletePlan>(`/prospects/${encodeURIComponent(domain)}/delete-plan`),

  /** Permanently deletes one prospect with its campaign items, drafts, conversation and audit events (Calendly
   *  bookings are kept). Items already sent or answered need `acknowledgeEngaged`. */
  deleteProspect: (domain: string, opts: { acknowledgeEngaged?: boolean } = {}) =>
    req<ProspectDeleteResult>(
      `/prospects/${encodeURIComponent(domain)}${opts.acknowledgeEngaged ? "?acknowledge_engaged=true" : ""}`,
      { method: "DELETE" },
    ),

  listCampaigns: () => req<Campaign[]>("/campaigns"),

  /** Cached prospects sorted by what adding them to THIS campaign would do. Reads only. */
  addableProspects: (campaignId: string, runId?: string) =>
    req<AddableProspects>(
      `/campaigns/${encodeURIComponent(campaignId)}/addable-prospects${runId ? `?run_id=${encodeURIComponent(runId)}` : ""}`),

  /** Put cached prospects into an existing campaign as Manual Review cards (exactly these domains, or a run's).
   *  Repeating it adds nothing twice; nothing is approved, moved to Pending or sent. */
  addProspectsToCampaign: (
    campaignId: string,
    body: { domains?: string[]; run_id?: string; tiers?: string[]; confirm_engaged?: boolean },
  ) =>
    req<AddProspectsReport>(`/campaigns/${encodeURIComponent(campaignId)}/prospects`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /** Check every unsent draft that has no recorded check (drafts made before the check existed). No model call. */
  checkCampaignDrafts: (campaignId: string) =>
    req<{ checked: number; already_checked: number; skipped: number }>(
      `/campaigns/${encodeURIComponent(campaignId)}/check-drafts`, { method: "POST" }),

  positioningStatus: () => req<PositioningStatus>("/positioning/status"),

  analytics: (campaignId: string) =>
    req<OutreachAnalytics>(`/analytics?campaign_id=${encodeURIComponent(campaignId)}`),

  createCampaign: (body: CampaignCreateRequest) =>
    req<{ campaign: Campaign; item_count: number; excluded_no_contact: ExcludedProspect[] }>("/campaigns", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // Seeds a fixed, safe-to-repeat Test Campaign with two synthetic prospects
  // (never real Research Agent data) for QA'ing the pipeline UI -- see
  // Outreach_Agent's ingest.create_test_campaign for the exact fixture.
  createTestCampaign: () =>
    req<{ campaign: Campaign; item_count: number }>("/campaigns/test", { method: "POST" }),

  campaignItems: (campaignId: string) => req<OutreachItem[]>(`/campaigns/${campaignId}/items`),

  deleteCampaign: (campaignId: string) =>
    req<{ status: string }>(`/campaigns/${campaignId}`, { method: "DELETE" }),

  /** The campaign as an Excel workbook (read-only). Resolves with the file and the name the server suggests;
   *  rejects with a message a person can read. */
  exportCampaignExcel: async (campaignId: string): Promise<{ blob: Blob; disposition: string | null }> => {
    let res: Response;
    try {
      res = await fetch(`${BASE}/campaigns/${encodeURIComponent(campaignId)}/export/excel`);
    } catch (e) {
      throw new Error(exportErrorMessage(null, "", e));
    }
    if (!res.ok) throw new Error(exportErrorMessage(res.status, await res.text().catch(() => "")));
    return { blob: await res.blob(), disposition: res.headers.get("Content-Disposition") };
  },

  /** Every campaign as one Excel workbook, a worksheet per campaign (read-only). Resolves with the file and the
   *  name the server suggests; rejects with a message a person can read. */
  exportAllCampaignsExcel: async (): Promise<{ blob: Blob; disposition: string | null }> => {
    let res: Response;
    try {
      res = await fetch(`${BASE}/campaigns/export/excel`);
    } catch (e) {
      throw new Error(exportErrorMessage(null, "", e));
    }
    if (!res.ok) throw new Error(exportErrorMessage(res.status, await res.text().catch(() => "")));
    return { blob: await res.blob(), disposition: res.headers.get("Content-Disposition") };
  },

  renameCampaign: (campaignId: string, name: string) =>
    req<{ campaign_id: string; name: string }>(`/campaigns/${campaignId}/rename`, {
      method: "POST",
      body: JSON.stringify({ name }),
    }),

  startSend: (campaignId: string) =>
    req<{ job_id: string | null; message?: string; items?: number }>(`/campaigns/${campaignId}/send`, {
      method: "POST",
    }),

  scheduleCampaign: (campaignId: string, scheduledAt: string | null) =>
    req<{ status: string; items_updated: number; sender_checked_at?: string | null }>(`/campaigns/${campaignId}/schedule`, {
      method: "POST",
      body: JSON.stringify({ scheduled_at: scheduledAt }),
    }),

  itemDetail: (itemId: string) =>
    req<{ item: OutreachItem; events: OutreachEvent[] }>(`/items/${itemId}`),

  itemPreview: (itemId: string) => req<MessagePreview>(`/items/${itemId}/preview`),

  reviseItem: (itemId: string, instruction: string) =>
    req<MessagePreview & DraftEditOutcome>(`/items/${itemId}/revise`, {
      method: "POST",
      body: JSON.stringify({ instruction }),
    }),

  /** Save an email the person wrote by hand, as typed. Nothing is sent. */
  saveDraft: (itemId: string, subject: string, body: string) =>
    req<MessagePreview & DraftEditOutcome>(`/items/${itemId}/draft`, {
      method: "POST",
      body: JSON.stringify({ subject, body }),
    }),

  /** Check the draft already stored (for a card fixed before the check existed). Nothing is sent. */
  recheckItem: (itemId: string) =>
    req<MessagePreview & DraftEditOutcome>(`/items/${itemId}/recheck`, { method: "POST" }),

  redraftItem: (itemId: string) =>
    req<MessagePreview & { stage: Stage } & Partial<Pick<DraftEditOutcome,
      "to_email" | "recipient" | "recipient_status" | "verification" | "recipient_approved" | "send_blocked" | "hold_reasons"
    >>>(`/items/${itemId}/redraft`, { method: "POST" }),

  approveItem: (itemId: string) => req<{ status: string }>(`/items/${itemId}/approve`, { method: "POST" }),

  /** Every stored contact for this item's company, best recipient first, with why. Reads only; spends nothing. */
  itemContacts: (itemId: string) => req<ItemContacts>(`/items/${itemId}/contacts`),

  /** Make another stored contact the recipient of an unsent item. The item always returns to Needs Review. */
  changeRecipient: (itemId: string, email: string) =>
    req<RecipientChangeResult>(`/items/${itemId}/recipient`, { method: "POST", body: JSON.stringify({ email }) }),

  /** The company's contact manager: every contact it holds (Research's and typed in), the default, the history. */
  prospectContacts: (domain: string, itemId?: string) =>
    req<ItemContacts>(`/prospects/${encodeURIComponent(domain)}/contacts${itemId ? `?item_id=${encodeURIComponent(itemId)}` : ""}`),

  /** Add a contact to the company itself (unverified; a duplicate address adds nothing). Never approves or sends. */
  addProspectContact: (domain: string, input: CompanyContactInput) =>
    req<CompanyContactResult>(`/prospects/${encodeURIComponent(domain)}/contacts`, { method: "POST", body: JSON.stringify(input) }),

  /** Make one of the company's contacts its default (what the Prospects page shows). Campaigns keep their own. */
  setDefaultContact: (domain: string, email: string) =>
    req<{ domain: string; default: string; changed: boolean }>(
      `/prospects/${encodeURIComponent(domain)}/default-contact`, { method: "POST", body: JSON.stringify({ email }) }),

  /** Add a contact by hand (unverified) and/or save the email as typed. Never approves, never sends. */
  addManualContact: (itemId: string, input: ManualContactInput) =>
    req<ManualContactResult>(`/items/${itemId}/contact`, { method: "POST", body: JSON.stringify(input) }),

  redraftGenericItems: (campaignId: string) =>
    req<{
      checked: number; upgraded: number; still_generic: number;
      /** Why the still-generic ones stayed generic: a count per failure code, and one sentence per code. */
      failures?: Record<string, number>; failure_message?: Record<string, string>;
      /** How many failed redrafts left the item's existing text untouched. */
      kept_existing?: number;
    }>(
      `/campaigns/${campaignId}/redraft-generic`,
      { method: "POST" },
    ),

  scheduleItem: (itemId: string, scheduledAt: string | null) =>
    req<{ status: string; sender_checked_at?: string | null }>(`/items/${itemId}/schedule`, {
      method: "POST",
      body: JSON.stringify({ scheduled_at: scheduledAt }),
    }),

  deleteItem: (itemId: string) =>
    req<{ status: string }>(`/items/${itemId}`, { method: "DELETE" }),

  setItemStage: (itemId: string, stage: "waiting" | "replied" | "booked" | "not_interested" | "bounced") =>
    req<{ status: string }>(`/items/${itemId}/stage`, {
      method: "POST",
      body: JSON.stringify({ stage }),
    }),

  // --- Conversation Agent -------------------------------------------------

  conversationSettings: (campaignId: string) =>
    req<ConversationSettings>(`/campaigns/${campaignId}/conversation/settings`),

  setConversationSettings: (campaignId: string, body: ConversationSettingsUpdate) =>
    req<ConversationSettings>(`/campaigns/${campaignId}/conversation/settings`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // One conversation cycle, run now -- the "Check replies" button. Returns a
  // no-op result rather than an error when the agent is off, so the UI can
  // explain why nothing happened.
  conversationTick: (campaignId: string) =>
    req<TickResult>(`/campaigns/${campaignId}/conversation/tick`, { method: "POST" }),

  // --- Automatic polling -----------------------------------------------------

  automationStatus: () => req<AutomationStatus>(`/automation/status`),

  setAutomationInterval: (intervalMinutes: number) =>
    req<AutomationStatus>(`/automation/settings`, {
      method: "PATCH",
      body: JSON.stringify({ interval_minutes: intervalMinutes }),
    }),

  setAutomationEnabled: (enabled: boolean) =>
    req<AutomationStatus>(`/automation/settings`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    }),

  /** Run one polling cycle now (same lease as the scheduler). */
  runAutomation: () =>
    req<{ result: { status: string; errors: string[] }; status: AutomationStatus }>(
      `/automation/run`, { method: "POST" },
    ),

  itemConversation: (itemId: string) => req<ItemConversation>(`/items/${itemId}/conversation`),

  // Compose a reply to the item's latest inbound message on demand -- the
  // drawer's "Draft a reply" button. A retry of the same drafting a tick
  // already attempts once per new reply; exists for when that first attempt
  // failed (an LLM call errored or timed out) or was never run because the
  // agent was off when the reply arrived.
  draftConversationReply: (itemId: string) =>
    req<{ status: string; message_id: string; draft_pending: boolean; subject: string; body: string }>(
      `/items/${itemId}/conversation/draft`,
      { method: "POST" },
    ),

  // Sends a draft a person approved. Deliberately works while the agent is
  // switched off -- a human clicking send is the authorization.
  sendConversationDraft: (messageId: string) =>
    req<{ status: string; message_id: string; provider_message_id: string | null }>(
      `/conversation/messages/${messageId}/send`,
      { method: "POST" },
    ),

  discardConversationDraft: (messageId: string) =>
    req<{ status: string }>(`/conversation/messages/${messageId}`, { method: "DELETE" }),

  // Edits an already-drafted reply per a free-text instruction, in place --
  // same contract as reviseItem for a cold-outreach draft.
  reviseConversationDraft: (messageId: string, instruction: string) =>
    req<{ status: string; message_id: string; subject: string; body: string }>(
      `/conversation/messages/${messageId}/revise`,
      { method: "POST", body: JSON.stringify({ instruction }) },
    ),

  // Fully regenerates a pending draft from scratch -- same contract as
  // redraftItem for a cold-outreach draft.
  redraftConversationDraft: (messageId: string) =>
    req<{ status: string; message_id: string; subject: string; body: string }>(
      `/conversation/messages/${messageId}/redraft`,
      { method: "POST" },
    ),

  // Every prospect currently in the Booked stage, across every campaign.
  // Unfiltered -- kept exactly as-is (zero args, flat array) since it's what
  // the reminder banner uses; the Bookings page itself uses
  // listBookingsFiltered below for real search/filter/sort.
  listBookings: () => req<BookingEntry[]>("/bookings"),

  // Server-side filtered/sorted bookings -- same /bookings route,
  // differentiated by query params (see api.py's list_bookings). No
  // page/page_size here, so the response stays the flat-array shape.
  listBookingsFiltered: (query: BookingsQuery) => {
    const params = new URLSearchParams();
    if (query.status) params.set("status", query.status);
    if (query.dateFrom) params.set("date_from", query.dateFrom);
    if (query.dateTo) params.set("date_to", query.dateTo);
    if (query.search) params.set("search", query.search);
    if (query.sort) params.set("sort", query.sort);
    if (query.order) params.set("order", query.order);
    const qs = params.toString();
    return req<BookingEntry[]>(`/bookings${qs ? `?${qs}` : ""}`);
  },

  jobStatus: (jobId: string) => req<JobSnapshot>(`/jobs/${jobId}`),

  jobSocket: (jobId: string, onMessage: (s: JobSnapshot) => void): WebSocket => {
    const wsBase = BASE.replace(/^http/, "ws");
    const ws = new WebSocket(withToken(`${wsBase}/jobs/${jobId}/ws`));
    ws.onmessage = (ev) => onMessage(JSON.parse(ev.data));
    return ws;
  },
};
