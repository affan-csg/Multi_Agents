import type { AddableProspects } from "../agents/outreach";
import { addableNote } from "../addProspects";

type Row = AddableProspects["prospects"][number];

interface ListProps {
  rows: Row[];
  picked: Set<string>;
  onToggle: (domain: string) => void;
  disabled?: boolean;
}

/** The cached companies with what adding each to THIS campaign would do. Only an addable company can be ticked; the
 *  others say why not (already here, queued elsewhere, not eligible). */
export function AddableList({ rows, picked, onToggle, disabled }: ListProps) {
  if (!rows.length) return <p className="hint">No cached prospects. Import a research run from the Prospects page first.</p>;
  return (
    <ul className="recipient-list" aria-label="Cached prospects">
      {rows.map((p) => {
        const addable = p.status === "addable";
        const note = addableNote(p);
        return (
          <li key={p.domain} className={`recipient-row${addable ? "" : " recipient-row--muted"}`}>
            <label>
              <input
                type="checkbox"
                checked={addable && picked.has(p.domain)}
                disabled={!addable || disabled}
                onChange={() => onToggle(p.domain)}
              />{" "}
              <strong>{p.name || p.domain}</strong>
              <span className="hint"> {p.domain}{p.tier ? ` · Tier ${p.tier}` : ""}{p.score != null ? ` · ${Math.round(p.score)}` : ""}</span>
            </label>
            {note && <p className="hint">{note}</p>}
          </li>
        );
      })}
    </ul>
  );
}
