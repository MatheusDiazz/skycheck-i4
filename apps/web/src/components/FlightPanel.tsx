import type { Fact, FlightDetail } from "../api";
import { formatLocalTime } from "../lib/feedAge";
import { etaRows, routeLabel } from "../lib/flightView";
import { COLOR_ICON } from "../lib/segmentView";
import { HitList } from "./SegmentDetail";

export function FlightPanel({
  detail,
  facts,
  onClose,
  lost = false,
}: {
  detail: FlightDetail;
  facts: Fact[];
  onClose: () => void;
  lost?: boolean;
}) {
  const f = detail.flight;
  return (
    <section className="flight-panel" data-testid="flight-panel" aria-label={`Flight ${f.id} panel`}>
      <header>
        <h2>
          {f.id} <span className="sim-tag">SIM</span> {routeLabel(f.route_id, f.timings)}
        </h2>
        <button type="button" onClick={onClose} aria-label="Close flight panel">
          ×
        </button>
      </header>
      {lost && (
        <p className="err" data-testid="panel-lost">
          NO DATA: connection lost, treated as red.
        </p>
      )}
      <p className="muted">Status at this flight&apos;s ETAs (not now).</p>
      <ol data-testid="eta-list">
        {etaRows(detail).map((r) => (
          <li key={r.segmentId} data-testid="eta-row">
            <strong>{r.segmentId}</strong> · {formatLocalTime(r.enterAt)} to {formatLocalTime(r.exitAt)}{" "}
            <span className={`color-chip color-${r.color}`}>
              <span aria-hidden="true">{COLOR_ICON[r.color]} </span>
              {r.label}
            </span>
            {r.status === null ? (
              <p className="err">No data: no status at this ETA, treated as red.</p>
            ) : (
              <HitList status={r.status} facts={facts} />
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
