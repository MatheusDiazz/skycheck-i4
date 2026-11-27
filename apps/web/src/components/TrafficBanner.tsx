import { useAlerts } from "../hooks/useM4";
import { useCycle } from "../hooks/useCycle";
import { AlertRow } from "./AlertsPanel";

/** Unseen traffic alerts sit at the top of the map until someone presses Seen. */
export function TrafficBanner() {
  const alerts = useAlerts();
  const cycle = useCycle();
  const unseen = (alerts.data ?? []).filter((a) => a.kind === "traffic" && a.seen_by === null);
  if (unseen.length === 0) return null;
  const label = cycle.data?.traffic_label;
  return (
    <div className="traffic-banner" role="alert" data-testid="traffic-banner">
      <strong>Traffic alert</strong>
      {label && /recorded/i.test(label) && <div data-testid="traffic-banner-label">{label}</div>}
      <ul className="log-list">
        {unseen.map((a) => (
          <AlertRow key={a.id} alert={a} />
        ))}
      </ul>
    </div>
  );
}
