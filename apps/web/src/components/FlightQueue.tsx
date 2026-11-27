import type { FlightDetail } from "../api";
import { formatLocalTime } from "../lib/feedAge";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";
import { etaRows, orderQueue, routeLabel } from "../lib/flightView";
import { useUi } from "../store/ui";

export function FlightCard({ detail, lost = false }: { detail: FlightDetail; lost?: boolean }) {
  const selected = useUi((s) => s.selectedFlight);
  const select = useUi((s) => s.selectFlight);
  const f = detail.flight;
  const label = routeLabel(f.route_id, f.timings);
  return (
    <li className={`flight-card${f.state === "landed" ? " landed" : ""}`} data-testid="flight-card">
      <button
        type="button"
        aria-pressed={selected === f.id}
        aria-label={`Flight ${f.id} ${label}`}
        onClick={() => select(selected === f.id ? null : f.id)}
      >
        <div className="fc-head">
          <strong>{f.id}</strong>
          {f.sim && (
            <span className="sim-tag" data-testid="sim-tag">
              SIM
            </span>
          )}
          <span className={`color-chip color-${f.status}`} data-testid="flight-chip">
            <span aria-hidden="true">{COLOR_ICON[f.status]} </span>
            {lost ? "NO DATA" : COLOR_LABEL[f.status]}
          </span>
        </div>
        <div>
          {label} · departs {formatLocalTime(f.departure_at)} · {f.state}
        </div>
        <div className="strip" aria-label="Segment colors at ETA">
          {etaRows(detail).map((r) => (
            <span key={r.segmentId} className={`color-chip color-${r.color}`} title={`${r.segmentId} ${r.label}`}>
              {COLOR_ICON[r.color]}
            </span>
          ))}
        </div>
      </button>
    </li>
  );
}

export function FlightQueue({
  flights,
  error,
  lost = false,
}: {
  flights: FlightDetail[] | undefined;
  error: boolean;
  lost?: boolean;
}) {
  const { active, landed } = orderQueue(flights ?? []);
  return (
    <section className="flight-queue" aria-label="Flight queue">
      <h2>Flight queue</h2>
      {error && <p className="err">Flights unavailable</p>}
      {!error && flights && flights.length === 0 && <p className="muted">No flights.</p>}
      <ul data-testid="flight-queue">
        {active.map((d) => (
          <FlightCard key={d.flight.id} detail={d} lost={lost} />
        ))}
        {landed.map((d) => (
          <FlightCard key={d.flight.id} detail={d} lost={lost} />
        ))}
      </ul>
    </section>
  );
}
