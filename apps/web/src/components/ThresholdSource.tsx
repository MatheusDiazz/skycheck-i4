import type { SegmentStatus } from "../api";
import { describeSource, sourcesInUse } from "../lib/thresholdSource";

/** A threshold source, always shown with its label (rule 9). Unconfirmed is never hidden. */
export function ThresholdSource({ source }: { source: string }) {
  const v = describeSource(source);
  if (v.kind === "confirmed") return <span data-testid="threshold-source">{v.label}</span>;
  return (
    <span className={`badge badge-${v.kind}`} title={v.title} data-testid="threshold-source" data-kind={v.kind}>
      {v.kind === "unconfirmed" ? "⚠ " : ""}
      {v.label}
      <span className="sr-only"> ({v.raw})</span>
    </span>
  );
}

/** "Threshold sources in use" strip for legends and report links. */
export function SourcesInUse({ statuses }: { statuses: SegmentStatus[] | undefined }) {
  const list = sourcesInUse(statuses);
  if (list.length === 0) return null;
  return (
    <div className="muted" data-testid="sources-in-use">
      Thresholds:{" "}
      {list.map((s, i) => (
        <span key={s}>
          {i > 0 && ", "}
          <ThresholdSource source={s} />
        </span>
      ))}
    </div>
  );
}
