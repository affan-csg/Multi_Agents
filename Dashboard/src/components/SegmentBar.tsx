import { share, type Segment } from "../outreachAnalytics";

/** One horizontal bar split into parts that add up to a whole, with a legend
 *  giving each part's count and share. Easier to read than a chart when the
 *  question is "out of N, how many ended where?". */
export function SegmentBar({ segments, label }: { segments: Segment[]; label: string }) {
  const total = segments.reduce((sum, s) => sum + s.value, 0);
  const summary = segments.map((s) => `${s.label}: ${s.value} (${share(s.value, total)})`).join(", ");
  return (
    <div className="segbar">
      <div className="segbar-track" role="img" aria-label={`${label}. ${summary}`}>
        {total === 0 ? (
          <span className="segbar-empty">Nothing yet</span>
        ) : (
          segments
            .filter((s) => s.value > 0)
            .map((s) => (
              <span
                key={s.key}
                className="segbar-seg"
                style={{ width: `${(100 * s.value) / total}%`, background: s.color }}
                title={`${s.label}: ${s.value} (${share(s.value, total)})`}
              >
                {(100 * s.value) / total >= 8 ? s.value.toLocaleString() : ""}
              </span>
            ))
        )}
      </div>
      <ul className="segbar-legend">
        {segments.map((s) => (
          <li key={s.key} className={s.value === 0 ? "segbar-item segbar-item--zero" : "segbar-item"}>
            <span className="segbar-dot" style={{ background: s.color }} />
            <span className="segbar-label">{s.label}</span>
            <strong className="segbar-value">{s.value.toLocaleString()}</strong>
            <span className="segbar-pct">{share(s.value, total)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
