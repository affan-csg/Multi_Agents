import { useState } from "react";
import { outreachApi, type ManualContactResult, type OutreachItem } from "../agents/outreach";
import { contactFormProblem, type ContactForm } from "../manualContact";
import { ContactFormFields } from "./ContactFormFields";

interface Props {
  item: OutreachItem;
  companyName: string;
  onClose: () => void;
  /** The server's answer (what the card is now): the page mirrors it without a reload. */
  onSaved: (result: ManualContactResult) => void;
}

/** "Add Contact & Write Email": a person types the contact and writes (or edits) the email by hand.
 *  The contact is unverified. Saving never approves and never sends: the card stays in Manual Review until the
 *  person approves it there. The email may be left half-written and saved, then reopened later. */
export function AddContactModal({ item, companyName, onClose, onSaved }: Props) {
  const [form, setForm] = useState<ContactForm>({ name: "", position: "", email: "", linkedin_url: "", source_detail: "", notes: "" });
  const [subject, setSubject] = useState(item.subject ?? "");
  const [body, setBody] = useState(item.body ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  const contactTyped = Object.values(form).some((v) => (v ?? "").trim());
  const problem = contactTyped ? contactFormProblem(form) : null;
  // The starting text is whatever the card already holds (a generated draft). It is sent back only when the person
  // changed it, so a generated draft is never recorded as something they wrote.
  const draftChanged = subject !== (item.subject ?? "") || body !== (item.body ?? "");
  const canSave = !saving && (contactTyped ? problem === null : draftChanged && Boolean(subject.trim() || body.trim()));

  async function save() {
    setSaving(true);
    setError(null);
    setSaved(null);
    try {
      const result = await outreachApi.addManualContact(item.item_id, {
        ...(contactTyped ? {
          name: form.name, position: form.position, email: form.email, linkedin_url: form.linkedin_url,
          source_detail: form.source_detail, notes: form.notes,
        } : {}),
        ...(draftChanged ? { subject, body } : {}),
      });
      onSaved(result);
      setSaved(contactTyped
        ? "Contact and email saved. The card is in Manual Review; nothing was approved or sent."
        : "Email saved. Nothing was approved or sent.");
      if (contactTyped) onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="recipient-modal" role="dialog" aria-label="Add contact and write email" onClick={(e) => e.stopPropagation()}>
        <h3>Add contact &amp; write email · {companyName}</h3>
        <p className="hint">
          Research has no contact for this company, which does not stop it. Add who you will write to and write the
          email yourself. The address is saved as <strong>unverified</strong>. <strong>Nothing is approved or sent</strong>:
          the card stays in Manual Review until you approve it there.
        </p>

        <h4>Contact</h4>
        <ContactFormFields form={form} onChange={setForm} />
        {contactTyped && problem && <p className="hint recipient-warning">{problem}</p>}

        <h4>Email</h4>
        <p className="hint">
          To: <strong>{form.email.trim() || "(the work email above)"}</strong>. Write it yourself, or edit the starting
          text; you can save it half-written and come back to it.{" "}
          {(subject || body) && (
            <button type="button" className="link-button" onClick={() => { setSubject(""); setBody(""); }}>
              Clear and start blank
            </button>
          )}
        </p>
        <input type="text" className="edit-draft-subject" aria-label="Subject" placeholder="Subject"
          value={subject} onChange={(e) => setSubject(e.target.value)} />
        <textarea className="edit-draft-textarea" aria-label="Email body" rows={12} placeholder="Write the email here"
          value={body} onChange={(e) => setBody(e.target.value)} />

        {error && <p className="error-text">{error}</p>}
        {saved && <p className="hint">{saved}</p>}
        <div className="action-row">
          <button type="button" className="primary" onClick={save} disabled={!canSave}>
            {saving ? "Saving…" : contactTyped ? "Save contact & email" : "Save email"}
          </button>
          <button type="button" onClick={onClose} disabled={saving}>Close</button>
        </div>
      </div>
    </div>
  );
}
