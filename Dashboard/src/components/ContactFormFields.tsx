import type { ContactForm } from "../manualContact";

interface Props {
  form: ContactForm;
  onChange: (next: ContactForm) => void;
}

/** The fields of a contact a person types in: name, title, work email and LinkedIn address, then where it came
 *  from and notes (both optional). Presentational only: nothing here saves, verifies or approves anything. */
export function ContactFormFields({ form, onChange }: Props) {
  const set = (key: keyof ContactForm, value: string) => onChange({ ...form, [key]: value });
  return (
    <>
      <div className="field-group">
        <label>Full name
          <input type="text" aria-label="Full name" value={form.name} onChange={(e) => set("name", e.target.value)} />
        </label>
      </div>
      <div className="field-group">
        <label>Job title
          <input type="text" aria-label="Job title" value={form.position} onChange={(e) => set("position", e.target.value)} />
        </label>
      </div>
      <div className="field-group">
        <label>Work email
          <input type="email" aria-label="Work email" value={form.email} onChange={(e) => set("email", e.target.value)} />
        </label>
      </div>
      <div className="field-group">
        <label>LinkedIn profile URL (optional)
          <input type="url" aria-label="LinkedIn profile URL" value={form.linkedin_url}
            onChange={(e) => set("linkedin_url", e.target.value)} />
        </label>
      </div>
      <div className="field-group">
        <label>Source (optional): where did you find this contact?
          <input type="text" aria-label="Source" value={form.source_detail ?? ""}
            onChange={(e) => set("source_detail", e.target.value)} />
        </label>
      </div>
      <div className="field-group">
        <label>Notes (optional)
          <textarea aria-label="Notes" rows={3} value={form.notes ?? ""} onChange={(e) => set("notes", e.target.value)} />
        </label>
      </div>
    </>
  );
}
