import { useAlerts } from "../hooks/useM4";
import { useCycle } from "../hooks/useCycle";
import { AlertRow } from "./AlertsPanel";

/** Keep the unseen count visible while the map overlay is collapsed. */
export function TrafficBanner() {
  const alerts = useAlerts();
  const cycle = useCycle();
  const unseen = (alerts.data ?? []).filter((a) => a.kind === "traffic" && a.seen_by === null);
  if (unseen.length === 0) return null;
  const label = cycle.data?.traffic_label;
  return (
    <details className="traffic-banner" data-testid="traffic-banner">
      <summary><span role="status">Traffic alerts · {unseen.length} unseen</span></summary>
      <div className="traffic-banner-body">
        <ul className="log-list">
          {unseen.map((a) => (
            <AlertRow key={a.id} alert={a} />
          ))}
        </ul>
        {label && /recorded/i.test(label) && (
          <details className="flight-disclosure">
            <summary>Current traffic source</summary>
            <p className="muted" data-testid="traffic-banner-label">{label}</p>
          </details>
        )}
      </div>
    </details>
  );
}
