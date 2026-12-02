import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { Alert } from "../api";
import { errorDetail, postSeen } from "../api/m4";
import { useAlerts } from "../hooks/useM4";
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

export function AlertRow({ alert }: { alert: Alert }) {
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
      <div>{alert.message}</div>
      <div className="muted">
        {[alert.flight_id, alert.segment_id].filter(Boolean).join(" · ")} {formatLocalTime(alert.created_at)}
      </div>
      {alert.seen_by ? (
        <div className="muted" data-testid="alert-seen">
          Acknowledged
          {alert.seen_at && ` at ${formatLocalTime(alert.seen_at)}`}
        </div>
      ) : (
        <button type="button" disabled={!user || seen.isPending} onClick={() => seen.mutate()}>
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
