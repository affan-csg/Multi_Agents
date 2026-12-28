import { TOP_N_MODES, selectionLabel, type TopNMode } from "./topNSelection";

interface Props {
  mode: TopNMode;
  topN: string;
  onMode: (mode: TopNMode) => void;
  onTopN: (value: string) => void;
  later?: boolean;
  onLater?: (later: boolean) => void;
  disabled: boolean;
}

/** The four ways to choose who advances, as one choice: a custom number, every Tier A, A + B, or A + B + C. */
export function TopNSelector({ mode, topN, onMode, onTopN, later = false, onLater, disabled }: Props) {
  return (
    <div className="field-group field-group--wide">
      <label id="top-n-label">Top N to qualify + find contacts</label>
      <div className="region-grid region-grid--four" role="radiogroup" aria-labelledby="top-n-label">
        {TOP_N_MODES.map((m) => (
          <button
            key={m.mode}
            type="button"
            role="radio"
            aria-checked={m.mode === mode}
            className={`region-card${m.mode === mode ? " region-card--active" : ""}`}
            onClick={() => onMode(m.mode)}
            disabled={disabled}
          >
            <span className="region-card-head">
              <span className="region-card-radio" aria-hidden="true" />
              <span className="region-card-label">{m.label}</span>
            </span>
            <span className="region-card-hubs">{m.sub}</span>
          </button>
        ))}
      </div>
      {mode === "custom" && !later && (
        <input
          id="top-n"
          aria-label="Top N"
          style={{ marginTop: 10 }}
          value={topN}
          onChange={(e) => onTopN(e.target.value)}
          type="number"
          min={0}
          placeholder="25"
          disabled={disabled}
        />
      )}
      <label className="topn-refill-approve" style={{ marginTop: 10 }}>
        <input type="checkbox" checked={later} onChange={(e) => onLater?.(e.target.checked)} disabled={disabled} />
        Stop after scoring (Top N = 0). I will continue the run later from Companies; this tier choice is remembered.
      </label>
      <p className="hint top-n-selected" style={{ marginTop: 8 }}>
        <strong>Selected: {selectionLabel(mode, topN)}</strong>
      </p>
      <p className="hint" style={{ marginTop: 8 }}>
        {mode === "custom"
          ? "Every Tier A/B company is automatically qualified with AI and looked up on Hunter.io after scoring — this just caps how many (highest score first). Set to 0 to skip qualify/contacts entirely for this run. Hunter.io's free tier is 25 searches/month."
          : "No cap: every company of the chosen tier is qualified with AI and looked up on Hunter.io, however many there are, so a large run can use a lot of Hunter.io quota (free tier: 25 searches/month). It uses the tier each company is scored into — nothing about scoring changes."}
      </p>
    </div>
  );
}
