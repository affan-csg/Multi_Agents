import type { ItemContact, ItemContacts } from "../agents/outreach";

/** How an address reads to a person: what Hunter said, and what that means for sending. */
export function verificationLabel(verification: string | null | undefined): { label: string; tone: "ok" | "warn" | "bad" } {
  const v = (verification ?? "").toLowerCase().replace("-", "_");
  if (v === "valid") return { label: "Verified", tone: "ok" };
  if (v === "accept_all") return { label: "Accept-all", tone: "warn" };
  if (v === "invalid" || v === "disposable") return { label: v === "invalid" ? "Invalid" : "Disposable", tone: "bad" };
  return { label: "Unconfirmed", tone: "warn" };
}

/** Every stored contact of a company, best fit first: who they are, how sure the address is, where it came from and
 *  why they rank where they do. Presentational only. */
export function ContactList({
  data, picked, onPick,
}: { data: ItemContacts; picked: ItemContact | null; onPick: (c: ItemContact) => void }) {
  return (
    <div className="recipient-list">
      {data.contacts.map((c) => {
        const v = verificationLabel(c.verification);
        const chosen = picked?.email === c.email;
        return (
          <div
            key={c.email}
            className={`recipient-row${chosen ? " recipient-row--picked" : ""}${c.usable ? "" : " recipient-row--off"}`}
          >
            <div className="recipient-main">
              <div className="recipient-name">
                {c.name ?? "(no name on record)"}
                {c.current && <span className="recipient-tag">Current</span>}
                {c.recommended && <span className="recipient-tag recipient-tag--ok">Recommended</span>}
                {!c.suitable && c.usable && <span className="recipient-tag recipient-tag--warn">Not a recruiting role</span>}
              </div>
              <div className="hint">{c.position ?? "No job title on record"}</div>
              <div className="recipient-email">
                {c.email} <span className={`recipient-status recipient-status--${v.tone}`}>{v.label}</span>
              </div>
              <div className="hint">{c.why}</div>
              <div className="hint">
                Source: {c.source}
                {c.found_at ? ` · found ${c.found_at.slice(0, 10)}` : ""}
                {c.linkedin_url && (
                  <>
                    {" · "}
                    <a href={c.linkedin_url} target="_blank" rel="noreferrer">LinkedIn</a>
                  </>
                )}
              </div>
            </div>
            <button type="button" disabled={!c.usable || c.current || !data.can_change} onClick={() => onPick(c)}>
              {c.current ? "Current" : chosen ? "Selected" : "Select"}
            </button>
          </div>
        );
      })}
    </div>
  );
}
