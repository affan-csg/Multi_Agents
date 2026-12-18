/** Checks for the "Add contact & write email" form, so an obvious mistake is said before the request is sent.
 *  The server checks again (and is the authority): nothing here marks an address as valid. */

export interface ContactForm {
  name: string;
  position: string;
  email: string;
  linkedin_url: string;
  /** Where the contact came from, and notes: both optional. */
  source_detail?: string;
  notes?: string;
}

const ADDRESS = /^[^@\s,;<>()[\]\\"]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$/;
const LINKEDIN = /^https?:\/\/([a-z0-9-]+\.)?linkedin\.com\/\S+$/i;

/** What is wrong with a contact the person started typing, or null when it can be saved. */
export function contactFormProblem(form: ContactForm): string | null {
  if (!form.name.trim()) return "Add the contact's full name.";
  if (!form.position.trim()) return "Add the contact's job title.";
  if (!form.email.trim()) return "Add the contact's work email.";
  if (!ADDRESS.test(form.email.trim())) return "That does not look like an email address.";
  if (form.linkedin_url.trim() && !LINKEDIN.test(form.linkedin_url.trim())) {
    return "The LinkedIn address must be a linkedin.com link.";
  }
  return null;
}

/** An unsent card with nobody to write to: it can be neither approved nor sent until a contact is added. */
export function needsContact(item: { stage: string; recipient_status?: string; hold_reasons?: string[] }): boolean {
  if (item.stage !== "needs_review") return false;
  return item.recipient_status === "missing" || Boolean(item.hold_reasons?.includes("needs_contact"));
}

/** How to say a contact's address is known, for the contact manager: Research's own word for it, or "added by hand". */
export function contactOrigin(c: { manual?: boolean; source?: string; source_detail?: string | null; added_by?: string | null }): string {
  if (c.manual) return c.source_detail ? `Added by hand · ${c.source_detail}` : "Added by hand";
  const source = (c.source || "hunter").replace(/_/g, " ");
  return `Found by Research (${source})`;
}

/** One line for the history list. */
export function historyLine(h: { kind: string; email?: string; previous_email?: string; by: string }): string {
  const who = h.email ?? "a contact";
  switch (h.kind) {
    case "contact_added": return `Added ${who}`;
    case "default_changed": return `Company default changed to ${who}${h.previous_email ? ` (was ${h.previous_email})` : ""}`;
    case "recipient_changed": return `Email recipient changed to ${who}${h.previous_email ? ` (was ${h.previous_email})` : ""}`;
    case "recipient_chosen": return `${who} chosen as the recipient`;
    default: return `${h.kind.replace(/_/g, " ")}: ${who}`;
  }
}
