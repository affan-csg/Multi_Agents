import { useCallback, useEffect, useState } from "react";
import {
  outreachApi, type ItemContact, type ItemContacts, type ManualContactResult, type OutreachItem, type RecipientChangeResult,
} from "../agents/outreach";
import { contactFormProblem, contactOrigin, historyLine, type ContactForm } from "../manualContact";
import { verificationLabel } from "./RecipientContacts";
import { ContactFormFields } from "./ContactFormFields";

interface Props {
  domain: string;
  companyName: string;
  /** The campaign email being worked on, when opened from a card: then a contact can be chosen for that email. */
  item?: OutreachItem | null;
  onClose: () => void;
  /** This email's recipient changed (the server's answer: the card as it now stands, never pending, never sent). */
  onRecipientChanged?: (result: RecipientChangeResult | ManualContactResult) => void;
  /** The company's contacts or default changed (the Prospects page shows the default). */
  onContactsChanged?: () => void;
}

const EMPTY: ContactForm = { name: "", position: "", email: "", linkedin_url: "", source_detail: "", notes: "" };

/** The company's contact manager: everyone it holds (found by Research or typed in) with how sure each address is
 *  and where it came from, who the company default is, and, for a campaign email, who it is written to. A person can
 *  add a contact, make anyone the company default, or choose who one campaign's email goes to. Nothing here approves
 *  or sends anything; a recipient chosen for an email always lands the email back in Manual Review. */
export function ContactManagerModal({ domain, companyName, item, onClose, onRecipientChanged, onContactsChanged }: Props) {
  const [data, setData] = useState<ItemContacts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState<ContactForm>(EMPTY);
  const [makeDefault, setMakeDefault] = useState(false);
  const [useForEmail, setUseForEmail] = useState(Boolean(item));
  const [showHistory, setShowHistory] = useState(false);

  const load = useCallback(async () => {
    try {
      setData(await outreachApi.prospectContacts(domain, item?.item_id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [domain, item?.item_id]);

  useEffect(() => { void load(); }, [load]);

  async function run<T>(label: string, work: () => Promise<T>): Promise<T | null> {
    setBusy(label);
    setError(null);
    setNote(null);
    try {
      return await work();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return null;
    } finally {
      setBusy(null);
    }
  }

  async function useFor(c: ContactForm | ItemContact) {
    if (!item) return;
    const result = await run("recipient", () => outreachApi.changeRecipient(item.item_id, c.email));
    if (result) {
      onRecipientChanged?.(result);
      onContactsChanged?.();
      setNote("This email now goes to that person and is back in Manual Review. Nothing was approved or sent.");
      await load();
    }
  }

  async function makeCompanyDefault(c: ItemContact) {
    const result = await run("default", () => outreachApi.setDefaultContact(domain, c.email));
    if (result) {
      onContactsChanged?.();
      setNote(result.changed ? "Company default updated. Campaigns that already have a recipient keep theirs." : "Already the company default.");
      await load();
    }
  }

  async function addContact() {
    if (contactFormProblem(form)) return;
    const input = {
      name: form.name, position: form.position, email: form.email, linkedin_url: form.linkedin_url || undefined,
      source_detail: form.source_detail || undefined, notes: form.notes || undefined,
    };
    const result = item
      ? await run("add", () => outreachApi.addManualContact(item.item_id, { ...input, select: useForEmail }))
      : await run("add", () => outreachApi.addProspectContact(domain, { ...input, make_default: makeDefault }));
    if (!result) return;
    if (item) onRecipientChanged?.(result as ManualContactResult);
    onContactsChanged?.();
    const dup = (result as { duplicate_of?: string | null }).duplicate_of;
    const similar = (result as { similar_to?: string | null }).similar_to;
    setNote(dup
      ? `That address is already held${dup === "research" ? " (found by Research)" : ""}, so nothing new was added.`
      : `Contact added as unverified.${similar ? ` Another contact (${similar}) has the same LinkedIn profile.` : ""} Nothing was approved or sent.`);
    setForm(EMPTY);
    setAdding(false);
    await load();
  }

  const problem = Object.values(form).some((v) => (v ?? "").trim()) ? contactFormProblem(form) : "empty";
  const canChange = Boolean(item && data?.can_change);

  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="recipient-modal" role="dialog" aria-label="Contacts" onClick={(e) => e.stopPropagation()}>
        <h3>Contacts · {companyName}</h3>
        <p className="hint">
          Everyone held for this company, found by Research or added by hand. The <strong>company default</strong> is the
          contact the Prospects page shows; each campaign email keeps its own recipient. Contacts added by hand are{" "}
          <strong>unverified</strong>. <strong>Nothing is approved or sent</strong> from here.
        </p>

        {error && <p className="error-text">{error}</p>}
        {note && <p className="hint">{note}</p>}
        {!data && !error && <p className="hint">Loading contacts…</p>}
        {data && data.contacts.length === 0 && <p className="hint">No contacts yet. Add one below.</p>}

        {data && data.contacts.length > 0 && (
          <div className="recipient-list" data-testid="contact-manager-list">
            {data.contacts.map((c) => {
              const v = verificationLabel(c.verification);
              return (
                <div key={c.email} className={`recipient-row${c.current ? " recipient-row--picked" : ""}${c.usable ? "" : " recipient-row--off"}`}>
                  <div className="recipient-row-main">
                    <strong>{c.name ?? c.email}</strong>
                    {c.position && <span> · {c.position}</span>}
                    <div className="hint">
                      {c.email}{" "}
                      <span className={`recipient-status recipient-status--${v.tone}`}>{c.manual ? "Unverified (added by hand)" : v.label}</span>
                      {c.default && <span className="recipient-tag">Company default</span>}
                      {c.current && <span className="recipient-tag">This email goes here</span>}
                    </div>
                    <div className="hint">{contactOrigin(c)}</div>
                    {c.notes && <div className="hint">Notes: {c.notes}</div>}
                    {c.linkedin_url && <div className="hint"><a href={c.linkedin_url} target="_blank" rel="noreferrer">LinkedIn</a></div>}
                    <div className="hint">{c.why}</div>
                  </div>
                  <div className="action-row">
                    {canChange && !c.current && c.usable && (
                      <button type="button" onClick={() => useFor(c)} disabled={busy !== null}>Use for this email</button>
                    )}
                    {!c.default && c.usable && (
                      <button type="button" onClick={() => makeCompanyDefault(c)} disabled={busy !== null}>Make company default</button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {!adding ? (
          <div className="action-row">
            <button type="button" className="mint" onClick={() => setAdding(true)}>Add contact</button>
          </div>
        ) : (
          <div className="drawer-panel">
            <h4>Add a contact</h4>
            <ContactFormFields form={form} onChange={setForm} />
            {problem && problem !== "empty" && <p className="hint recipient-warning">{problem}</p>}
            {item ? (
              <label className="hint">
                <input type="checkbox" checked={useForEmail} onChange={(e) => setUseForEmail(e.target.checked)} />{" "}
                Use for this email (also becomes the company default; the email goes back to Manual Review)
              </label>
            ) : (
              <label className="hint">
                <input type="checkbox" checked={makeDefault} onChange={(e) => setMakeDefault(e.target.checked)} />{" "}
                Make this the company default contact
              </label>
            )}
            <div className="action-row">
              <button type="button" className="primary" onClick={addContact} disabled={busy !== null || problem !== null}>
                {busy === "add" ? "Adding…" : "Add contact"}
              </button>
              <button type="button" onClick={() => { setAdding(false); setForm(EMPTY); }} disabled={busy !== null}>Cancel</button>
            </div>
          </div>
        )}

        {data && (data.history?.length ?? 0) > 0 && (
          <div className="recipient-more">
            <button type="button" className="link-button" onClick={() => setShowHistory((v) => !v)}>
              {showHistory ? "Hide history" : `Show history (${data.history!.length})`}
            </button>
            {showHistory && (
              <ul data-testid="contact-history">
                {data.history!.map((h, i) => (
                  <li key={`${h.at}-${i}`} className="hint">{h.at.slice(0, 16).replace("T", " ")} · {historyLine(h)} · {h.by}</li>
                ))}
              </ul>
            )}
          </div>
        )}

        <div className="action-row">
          <button type="button" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}
