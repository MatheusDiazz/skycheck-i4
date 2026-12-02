import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { Alert } from "../api";
import { errorDetail, postSeen } from "../api/m4";
import { useAlerts } from "../hooks/useM4";
import { useInspectionWallTime } from "../hooks/useInspection";
import { formatLocalTime } from "../lib/feedAge";
import { useUser } from "../store/user";

export const unseenCount = (alerts: Alert[] | undefined): number =>
  (alerts ?? []).filter((a) => a.seen_by === null).length;

const alertLabels: Record<Alert["kind"], string> = {
  traffic: "Traffic",
  weather_change: "Weather change",
  feed_stale: "Stale feed",
  hold_cleared: "Hold cleared",
};

function TrafficAlertSummary({ alert }: { alert: Alert }) {
  // Alerts persist beyond their originating cycle. Match the stored conflict message
  // and keep its original text available, including the zone and replay attribution.
  const fields = /^aircraft (.+?) predicted (\d+(?:\.\d+)?) mi \/ (?:(\d+) ft|altitude unknown) from (SIM-\d+)(?: near (\S+) entry)? at ((?:[01]\d|2[0-3]):[0-5]\d)Z \(alert zone /.exec(alert.message);
  if (!fields || fields[4] !== alert.flight_id) {
    return (
      <div>
        {alert.message}
        <div className="muted">{[alert.flight_id, alert.segment_id].filter(Boolean).join(" · ")}</div>
      </div>
    );
  }
  const [, aircraft, lateral, vertical, flight, entry, closest] = fields;
  return (
    <div className="traffic-alert-summary">
      <strong>{flight} · Aircraft {aircraft}</strong>
      {(alert.segment_id || entry) && (
        <div className="muted">{[alert.segment_id, entry && `${entry} entry`].filter(Boolean).join(" · ")}</div>
      )}
      <dl className="traffic-alert-metrics">
        <div><dt>Lateral separation</dt><dd>{lateral} mi</dd></div>
        <div><dt>Vertical separation</dt><dd>{vertical ? `${vertical} ft` : "Unknown"}</dd></div>
        <div><dt>Predicted closest pass</dt><dd>{closest} UTC</dd></div>
      </dl>
      <details className="flight-disclosure">
        <summary>Alert details and source</summary>
        <p>{alert.message}</p>
      </details>
    </div>
  );
}

export function AlertRow({ alert }: { alert: Alert }) {
  const paused = useInspectionWallTime() !== undefined;
  const user = useUser((s) => s.user);
  const qc = useQueryClient();
  const seen = useMutation({
    mutationFn: () => {
      if (!user) throw new Error("Pick who you are first");
      return postSeen(alert.id, { user: user.name, role: user.role });
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["alerts"] }),
  });
  return (
    <li data-testid="alert-row" className={alert.seen_by ? "alert seen" : "alert"}>
      <div>
        <span className="badge">{alertLabels[alert.kind]}</span>
        {alert.sim && <span className="sim-tag">SIM</span>}
      </div>
      {alert.kind === "traffic" ? <TrafficAlertSummary alert={alert} /> : <div>{alert.message}</div>}
      <div className="muted">
        {alert.kind !== "traffic" && [alert.flight_id, alert.segment_id].filter(Boolean).join(" · ")}{" "}
        Alert issued {formatLocalTime(alert.created_at)}
      </div>
      {alert.seen_by ? (
        <div className="muted" data-testid="alert-seen">
          Acknowledged
          {alert.seen_at && ` at ${formatLocalTime(alert.seen_at)}`}
        </div>
      ) : (
        <button type="button" disabled={paused || !user || seen.isPending} onClick={() => seen.mutate()}>
          Seen
        </button>
      )}
      {seen.isError && <span className="err"> {errorDetail(seen.error)}</span>}
    </li>
  );
}

export function AlertsPanel({ flightId }: { flightId: string | null }) {
  const q = useAlerts();
  const alerts = [...(q.data ?? [])].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  const unseen = alerts.filter((a) => a.seen_by === null);
  const acknowledged = alerts.filter((a) => a.seen_by !== null);
  const forOtherFlights = (a: Alert) => flightId !== null && a.flight_id !== null && a.flight_id !== flightId;
  const relevant = unseen.filter((a) => !forOtherFlights(a));
  const other = unseen.filter(forOtherFlights);
  const render = (items: Alert[]) => (
    <ul className="log-list">{items.map((a) => <AlertRow key={a.id} alert={a} />)}</ul>
  );
  return (
    <section data-testid="alerts-panel" aria-label="Alerts">
      <h3>{flightId ? "Flight and system alerts" : "Unseen alerts"}</h3>
      {q.isError && <p className="err">Alerts unavailable</p>}
      {q.data && relevant.length === 0 && <p className="muted">No unseen alerts here.</p>}
      {relevant.length > 0 && render(relevant)}
      {other.length > 0 && (
        <details className="flight-disclosure">
          <summary>Other flights · {other.length} unseen</summary>
          {render(other)}
        </details>
      )}
      {acknowledged.length > 0 && (
        <details className="flight-disclosure">
          <summary>Acknowledged alerts · {acknowledged.length}</summary>
          {render(acknowledged)}
        </details>
      )}
    </section>
  );
}
