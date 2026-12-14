import type {
  AssessmentEvidenceStatus,
  AssessmentHiringModel,
  AssessmentMembership,
  AssessmentOpenness,
  CompanyResearchAssessmentSummary,
  ResearchReadiness,
} from "../agents/research";

export interface AssessmentFilters {
  category: "" | "startup" | "smb" | "system_integrator";
  membership: "" | AssessmentMembership;
  hiringModel: "" | AssessmentHiringModel;
  regionalHiring: "" | AssessmentOpenness;
  openness: "" | AssessmentOpenness;
  readiness: "" | ResearchReadiness;
  evidenceStatus: "" | AssessmentEvidenceStatus;
}

export const EMPTY_ASSESSMENT_FILTERS: AssessmentFilters = {
  category: "",
  membership: "",
  hiringModel: "",
  regionalHiring: "",
  openness: "",
  readiness: "",
  evidenceStatus: "",
};

export const ASSESSMENT_CATEGORIES = [
  ["startup", "Startup"],
  ["smb", "SMB"],
  ["system_integrator", "System Integrator"],
] as const;

export const ASSESSMENT_HIRING_MODELS = [
  ["onshore", "Onshore — US talent"],
  ["nearshore", "Nearshore — LATAM talent"],
  ["offshore", "Offshore — Pakistan talent"],
] as const;

export const ASSESSMENT_READINESS: Array<[ResearchReadiness, string]> = [
  ["unverified_pipeline", "In Pipeline"],
  ["contact_enrichment_pending", "Contact Enrichment Pending"],
  ["fully_researched", "Fully Researched"],
  ["rejected", "Rejected"],
];

/** Stored values that read differently on screen: anything research found is "Verified". */
const VALUE_LABELS: Record<string, string> = {
  inferred: "Verified",
  validated: "Verified",
  not_validated: "Not Found",
  unavailable: "Not Found",
  unverified_pipeline: "In Pipeline",
};

/** Whether anyone assessed this model's openness to external staffing: a value other than unknown, linked
 *  evidence or a stated confidence. Research's automatic pipeline assesses regional hiring only. */
export function opennessAssessed(row: {
  openness: string;
  evidence_ids: string[];
  confidence: string | null;
}): boolean {
  return row.openness !== "unknown" || row.evidence_ids.length > 0 || !!row.confidence;
}

/** What regional hiring says, without presenting a missing finding as one: no evidence is "no evidence found". */
export function regionalHiringText(row: { regional_hiring: string; regional_hiring_evidence_ids: string[] }): string {
  if (row.regional_hiring === "unknown" && row.regional_hiring_evidence_ids.length === 0) return "No evidence found";
  return formatAssessmentValue(row.regional_hiring);
}

export function formatAssessmentValue(value: string): string {
  return VALUE_LABELS[value] ?? value.replace(/_/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

export function matchesAssessmentFilters(
  assessment: CompanyResearchAssessmentSummary | null | undefined,
  filters: AssessmentFilters,
): boolean {
  if (!Object.values(filters).some(Boolean)) return true;
  if (!assessment) return false;

  const categories = assessment.category_assessments ?? [];
  if (filters.category || filters.membership) {
    const categoryMatch = categories.some((row) =>
      (!filters.category || row.category === filters.category)
      && (!filters.membership || row.membership === filters.membership),
    );
    if (!categoryMatch) return false;
  }

  const hiringModels = assessment.hiring_model_assessments ?? [];
  if (filters.hiringModel || filters.regionalHiring || filters.openness) {
    const hiringMatch = hiringModels.some((row) =>
      (!filters.hiringModel || row.model === filters.hiringModel)
      && (!filters.regionalHiring || row.regional_hiring === filters.regionalHiring)
      && (!filters.openness || row.openness === filters.openness),
    );
    if (!hiringMatch) return false;
  }

  if (filters.readiness && assessment.readiness_status !== filters.readiness) return false;
  if (filters.evidenceStatus) {
    const statuses = [
      ...categories.map((row) => row.evidence_status),
      ...hiringModels.flatMap((row) => [row.regional_hiring_evidence_status, row.evidence_status]),
    ];
    // "inferred" reads as Verified, so the Verified filter includes it.
    const wanted = filters.evidenceStatus === "verified" ? ["verified", "inferred"] : [filters.evidenceStatus];
    if (!statuses.some((status) => wanted.includes(status))) return false;
  }
  return true;
}