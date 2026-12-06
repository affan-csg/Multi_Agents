import type { CompanyDetail, ReviewContacts } from "../agents/research";
import { Icon } from "./ui";

const REASON_LABEL: Record<string, string> = {
  no_contact_email: "No contact email",
  not_scored_in_run: "Not scored in this run",
  disqualified: "Disqualified",
  score_lineage_missing: "Score inputs not recorded",
  not_qualified_in_run: "Not qualified in this run",
  company_missing: "Company record missing",
  research_coverage_low: "Research incomplete",
  research_evidence_weak: "Evidence too weak",
  navigation_text_in_research: "Website menu text stored as facts",
  research_contradicted_by_source: "Source page disagrees",
  job_data_conflict: "Conflicting job data",
};

/** Why a company is not ready for Outreach. Nothing is shown when it is. */
export function HandoffStatus({ detail }: { detail: Pick<CompanyDetail, "handoff"> }) {
  const handoff = detail.handoff;
  if (!handoff || handoff.ready || handoff.reasons.length === 0) return null;
  return (
    <div className="card" style={{ marginBottom: 24 }}>
      <h3 className="card-title">
        <Icon name="send" size={16} />
        Not ready for Outreach
      </h3>
      <p className="card-sub">
        Held for review. Contacts alone do not make a company ready.
      </p>
      <ul>
        {handoff.reasons.map((reason) => (
          <li key={reason.code}>
            <strong>{REASON_LABEL[reason.code] || reason.code}</strong>: {reason.detail}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Shown instead of "No contacts found" when stored contacts are withheld. */
export function withheldContactsMessage(detail: Pick<CompanyDetail, "handoff_blocked">): string | null {
  const blocked = detail.handoff_blocked;
  if (!blocked) return null;
  const count = blocked.contacts_withheld;
  const held = `${count} stored contact${count === 1 ? " is" : "s are"} withheld from Outreach`;
  if (blocked.reason === "score_lineage_missing") {
    return `${held}: this company's score has no recorded input snapshot. Finding contacts again will not help; `
      + "a rescore that records the snapshot will.";
  }
  return `${held}: this company is held for review. Finding contacts again will not release them.`;
}

/** Held contacts, for a person to look at. Addresses are plain text on
 *  purpose: this list is for review, not for sending. */
export function ReviewContactList({ review }: { review: Pick<ReviewContacts, "review_contacts"> }) {
  return (
    <>
      <p className="card-sub"><strong>Review only</strong>: not eligible for Outreach.</p>
      {review.review_contacts.map((c) => (
        <div className="contact-card" key={c.email}>
          <div className="contact-name">
            {[c.first_name, c.last_name].filter(Boolean).join(" ") || c.email}
          </div>
          <div className="contact-role">{c.position || c.seniority || "—"}</div>
          <div className="contact-line">
            <Icon name="mail" size={14} />
            <span>{c.email}</span>
          </div>
        </div>
      ))}
    </>
  );
}
