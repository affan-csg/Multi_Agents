/** Typed client for the Feedback Learning / Optimization Agent's API
 *  (Outreach_Agent/src/outreach/learning/routes.py). Same backend as
 *  outreach.ts (this agent is mounted inside the Outreach Agent's own
 *  process), so it reuses that module's base URL rather than re-deriving
 *  one from the registry. */

import { outreachApi } from "./outreach";

const BASE = outreachApi.baseUrl;

export type Confidence = "low" | "medium" | "high";
export type InsightStatus = "active" | "insufficient_data" | "retired";
export type InsightCategory =
  | "cta" | "length" | "personalization" | "opening" | "subject" | "followup" | "human_edit_pattern"
  | "edit_vs_unedited";

export interface LearningOverview {
  total_draft_versions: number;
  active_insight_count: number;
  drafts_analyzed: number;
  human_edits_analyzed: number;
  confidence_counts: Record<Confidence, number>;
}

export interface MetricGroup {
  label: string;
  reply_rate?: number;
  n: number;
}

export interface LearningInsight {
  pattern_key: string;
  pattern_label: string;
  category: InsightCategory;
  description: string;
  evidence_count: number;
  metric_comparison: Record<string, unknown>;
  confidence: Confidence;
  status: InsightStatus;
  evidence_campaign_ids: string[];
  evidence_item_ids: string[];
  first_observed_at: string | null;
  last_updated_at: string | null;
}

export interface LearningInsightDetail extends LearningInsight {
  evidence_sample: DraftVersion[];
}

export interface LearningEvent {
  event_id: string;
  pattern_key: string;
  event_type: string;
  detail: Record<string, unknown>;
  created_at: string | null;
}

export interface DraftVersion {
  version_id: string;
  item_id: string;
  campaign_id: string;
  source: "revise" | "redraft" | "redraft_generic" | "conversation_revise" | "conversation_redraft" | "manual";
  message_id: string | null;
  before_subject: string | null;
  before_body: string | null;
  after_subject: string | null;
  after_body: string | null;
  instruction: string | null;
  subject_changed: boolean;
  opening_changed: boolean;
  cta_changed: boolean;
  cta_shortened: boolean;
  length_delta_chars: number | null;
  length_delta_words: number | null;
  shortened: boolean;
  lengthened: boolean;
  sentences_removed_count: number;
  personalization_delta: number;
  formatting_changed: boolean;
  outcome_stage: string | null;
  outcome_replied: boolean | null;
  outcome_positive_reply: boolean | null;
  outcome_booked: boolean | null;
  created_at: string | null;
}

export interface BeforeAfterComparison {
  metric: string;
  before: { value: number; n: number } | null;
  after: { value: number; n: number } | null;
  change_pct: number | null;
  insufficient_data: boolean;
}

export interface CampaignPerformance {
  campaign_id: string;
  name: string | null;
  sent: number;
  reply_rate: number;
  positive_reply_rate: number;
  booking_rate: number;
  no_reply_rate: number;
  failure_rate: number;
}

export interface FollowupBucket {
  followup_count: string;
  n: number;
  reply_rate: number;
}

export interface Recommendation {
  pattern_key: string;
  text: string;
  evidence_count: number;
  confidence: Confidence;
}

// --- Feedback pipeline (Outreach_Agent/src/outreach/learning/feedback_routes.py) -----------------------

/** ai_draft: the model's text; revision: the model's rewrite following a person's instruction; human_edit: text a
 *  person typed; system_edit: code changed only the greeting; approved / sent: the text approved / sent. */
export type SnapshotKind = "ai_draft" | "revision" | "human_edit" | "system_edit" | "approved" | "sent";
export type Lineage = "edited" | "unedited_ai" | "unknown";

export interface MigrationState { file: string; applied: boolean; message: string | null }

export interface OutcomeBlock {
  n: number; replied: number; positive: number; booked: number; declined: number;
  reply_rate: number | null; positive_rate: number | null;
}

export interface OutcomeSummary {
  sent: number; mature: number; waiting_to_mature: number; maturity_days: number;
  replied_so_far: number; positive_so_far: number; booked_so_far: number; declined_so_far: number;
  mature_overall: OutcomeBlock;
  mature_by_lineage: Record<Lineage, OutcomeBlock>;
}

export interface FeedbackOverview {
  migration: MigrationState;
  capture: {
    snapshots: number; by_kind: Partial<Record<SnapshotKind, number>>; items_with_snapshots: number;
    items_with_original_ai: number; items_with_typed_edit: number; items_with_directed_revision: number;
    items_approved: number; items_sent_recorded: number; backfilled_snapshots: number;
    comparable_edit_pairs: number; capture_failures: number;
  };
  examples: {
    enabled: boolean; max_per_prompt: number; eligible: number; with_positive_reply: number; style_only: number;
    excluded: Record<string, number>; from_backfill: number;
  };
  outcomes: OutcomeSummary;
  thresholds: {
    min_edits_for_pattern: number; min_group_size: number; min_effect_pct_points: number;
    recurring_pattern_pct: number; maturity_days: number;
  };
}

export interface FeedbackItemRow {
  item_id: string; research_domain: string; company: string; campaign_id: string; stage: string | null;
  sent_at: string | null; lineage: Lineage; kinds: SnapshotKind[]; original_ai_available: boolean;
  has_human_edit: boolean; has_revision: boolean; approved: boolean; sent: boolean; backfilled: boolean;
  last_snapshot_at: string | null;
}

export interface LifecycleSnapshot {
  snapshot_id: string; kind: SnapshotKind; source: string; actor: string; created_at: string | null;
  backfilled: boolean; original_ai_available: boolean | null; subject: string | null; body: string | null;
  instruction: string | null; detail: Record<string, unknown>; to_email: string | null; contact_name: string | null;
}

export interface FeedbackItemDetail {
  item_id: string; research_domain: string; company: string; stage: string | null; sent_at: string | null;
  snapshots: LifecycleSnapshot[]; compared: { before: string; after: string } | null;
  detected_patterns: Array<{ pattern_key: string; label: string }>; notes: string[]; lineage: Lineage;
}

export interface EditPatternRow {
  pattern_key: string; label: string; count: number; n: number; pct: number | null;
  status: "active" | "not_recurring" | "insufficient_data"; confidence: Confidence | null;
}

export interface StyleSummary {
  n: number; avg_words?: number; median_words?: number; avg_subject_words?: number; avg_csg_sentences?: number;
  pct_cta_question?: number; pct_subject_question?: number; pct_opening_specific?: number;
  pct_uses_contractions?: number; pct_you_focused?: number; pct_stock_phrases?: number;
  cta_kinds?: Record<string, number>;
}

export interface FeedbackPatterns {
  migration: MigrationState; edit_pairs: number; patterns: EditPatternRow[]; enough_edits_to_generalise: boolean;
  style_human_written: StyleSummary; style_unedited_ai: StyleSummary;
  edited_vs_unedited: {
    edited: OutcomeBlock; unedited_ai: OutcomeBlock; unknown_lineage: OutcomeBlock; comparable: boolean; statement: string;
  };
}

export interface FeedbackExample {
  item_id: string; research_domain: string; company: string; outcome: string; outcome_label: string;
  tier: string | null; industry: string | null; words: number; backfilled: boolean; campaign_id: string; subject: string;
}

export interface FeedbackExamples {
  eligible: FeedbackExample[]; excluded: Array<{ item_id: string; research_domain: string; reason: string }>; note: string;
}

export interface PromptUsageInsight {
  pattern_key: string; label: string; category: InsightCategory; status: InsightStatus; confidence: Confidence;
  evidence_count: number; in_prompts_now: boolean; why_not: string | null; prompt_line: string | null;
  included_in_prompts: number; last_included_at: string | null;
}

export interface PromptUsage {
  usage_logging: { applied: boolean; message: string | null };
  total_prompts_with_guidance: number; by_purpose: Record<string, number>; insights: PromptUsageInsight[];
  example_uses: Record<string, { uses: number; last_used: string | null }>; wording: string;
}

function qs(params?: Record<string, string | number | undefined | null>): string {
  if (!params) return "";
  const entries = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  if (!entries.length) return "";
  return `?${entries.map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`).join("&")}`;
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

export const learningApi = {
  overview: () => req<LearningOverview>("/learning/overview"),

  insights: (params?: { status?: string; category?: string }) =>
    req<LearningInsight[]>(`/learning/insights${qs(params)}`),

  insightDetail: (patternKey: string) =>
    req<LearningInsightDetail>(`/learning/insights/${encodeURIComponent(patternKey)}`),

  history: (limit = 50) => req<LearningEvent[]>(`/learning/history${qs({ limit })}`),

  humanEdits: (params?: { campaign_id?: string; limit?: number; offset?: number }) =>
    req<DraftVersion[]>(`/learning/human-edits${qs(params)}`),

  humanEditDetail: (versionId: string) =>
    req<DraftVersion>(`/learning/human-edits/${encodeURIComponent(versionId)}`),

  beforeAfter: (metric: string, window = 30) =>
    req<BeforeAfterComparison>(`/learning/performance/before-after${qs({ metric, window })}`),

  campaignComparison: () => req<CampaignPerformance[]>("/learning/performance/campaigns"),

  followupPerformance: () =>
    req<{ buckets: FollowupBucket[]; insufficient_data: boolean }>("/learning/performance/followups"),

  recommendations: () => req<Recommendation[]>("/learning/recommendations"),

  // Feedback pipeline: capture -> analysis -> prompts -> outcomes (read-only)
  feedbackOverview: () => req<FeedbackOverview>("/learning/feedback/overview"),
  feedbackItems: (limit = 100) => req<FeedbackItemRow[]>(`/learning/feedback/items${qs({ limit })}`),
  feedbackItem: (itemId: string) => req<FeedbackItemDetail>(`/learning/feedback/items/${encodeURIComponent(itemId)}`),
  feedbackPatterns: () => req<FeedbackPatterns>("/learning/feedback/patterns"),
  feedbackExamples: () => req<FeedbackExamples>("/learning/feedback/examples"),
  feedbackExamplePreview: (itemId: string) =>
    req<{ item_id: string; shown_subject: string; shown_body: string; outcome_label: string }>(
      `/learning/feedback/examples/${encodeURIComponent(itemId)}/preview`),
  feedbackPromptUsage: () => req<PromptUsage>("/learning/feedback/prompt-usage"),
};
