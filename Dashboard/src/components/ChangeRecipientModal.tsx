import { useEffect, useState } from "react";
import { outreachApi, type ItemContact, type ItemContacts, type OutreachItem, type RecipientChangeResult } from "../agents/outreach";
import { ContactList } from "./RecipientContacts";
import { researchApi } from "../agents/research";
import { Icon } from "./ui";

interface Props {
  item: OutreachItem;
  /** The research run the campaign came from; needed to ask Research for more contacts. */
  researchRunId: string | null;
  onClose: () => void;
  onChanged: (result: RecipientChangeResult) => void;
}

/** Lists every stored contact of the item's company and lets a person make another one the recipient.
 *  Nothing here sends anything: the item goes back to Needs Review and is approved again as usual. */
export function ChangeRecipientModal({ item, researchRunId, onClose, onChanged }: Props) {
  const [data, setData] = useState<ItemContacts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [picked, setPicked] = useState<ItemContact | null>(null);
  const [saving, setSaving] = useState(false);
  const [askSearch, setAskSearch] = useState(false);
  const [searchNote, setSearchNote] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    outreachApi
      .itemContacts(item.item_id)
      .then((d) => alive && setData(d))
      .catch((e) => alive && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      alive = false;
    };
  }, [item.item_id]);

  async function confirm() {
    if (!picked) return;
    setSaving(true);
    setError(null);
    try {
      onChanged(await outreachApi.changeRecipient(item.item_id, picked.email));
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }

  async function searchMore() {
    if (!researchRunId) return;
    setAskSearch(false);
    try {
      const r = await researchApi.startContacts(researchRunId, ["A", "B", "C"], false, [item.research_domain]);
      setSearchNote(
        r.job_id
          ? "Contact search queued in Research. When it finishes, use “Add prospects” on the campaign to bring the new people in, then reopen this list."
          : r.message ?? "Nothing to search: this company already has a suitable contact on file, or was searched in full recently.",
      );
    } catch (e) {
      setSearchNote(e instanceof Error ? e.message : String(e));
    }
  }

  const firstName = picked?.first_name ?? picked?.name?.split(" ")[0] ?? null;

  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="recipient-modal" role="dialog" aria-label="Change recipient" onClick={(e) => e.stopPropagation()}>
        <h3>Change recipient · {item.research_domain}</h3>
        <p className="hint">
          Pick who this email is addressed to. The greeting follows, the previous approval is cleared and the draft goes
          back to Needs Review. <strong>Nothing is sent.</strong>
        </p>

        {error && <p className="error-text">{error}</p>}
        {!data && !error && <p className="hint">Loading contacts…</p>}
        {data && !data.can_change && <p className="error-text">This item has been sent, so its recipient can no longer change.</p>}
        {data && !data.any_suitable && (
          <p className="hint recipient-warning">
            No stored contact is suitable for a recruiting email. This company needs contact discovery.
          </p>
        )}

        {data && <ContactList data={data} picked={picked} onPick={setPicked} />}

        {picked && (
          <div className="drawer-panel drawer-panel--attention">
            <p className="hint">
              Address the draft to <strong>{picked.name ?? picked.email}</strong>
              {firstName ? <> (greeting becomes “Hi {firstName},”)</> : null}.{" "}
              {picked.send_ready
                ? "Hunter confirmed this address."
                : "This address is not confirmed by Hunter, so you must approve it before it can be sent."}
            </p>
            <div className="action-row">
              <button type="button" onClick={() => setPicked(null)}>Cancel</button>
              <button type="button" className="primary" onClick={confirm} disabled={saving}>
                {saving ? "Changing…" : "Change recipient"}
              </button>
            </div>
          </div>
        )}

        <div className="recipient-more">
          <h4>Need someone else?</h4>
          {searchNote && <p className="hint">{searchNote}</p>}
          {!askSearch ? (
            <button type="button" onClick={() => setAskSearch(true)} disabled={!researchRunId}>
              <Icon name="search" size={14} /> Search for more contacts
            </button>
          ) : (
            <div className="drawer-panel">
              <p className="hint">
                This asks Hunter for more people at {item.research_domain}. A search costs credits on your Hunter plan
                (the existing quota protections apply, and a company already searched in full is skipped).
              </p>
              <div className="action-row">
                <button type="button" onClick={() => setAskSearch(false)}>Cancel</button>
                <button type="button" className="primary" onClick={searchMore}>Search</button>
              </div>
            </div>
          )}
        </div>

        <div className="action-row">
          <button type="button" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}
