import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { Alert } from "../api";
import { errorDetail, postSeen } from "../api/m4";
import { useAlerts } from "../hooks/useM4";
import { formatLocalTime } from "../lib/feedAge";
import { useUser } from "../store/user";

export const unseenCount = (alerts: Alert[] | undefined): number =>
  (alerts ?? []).filter((a) => a.seen_by === null).length;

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
        <span className="badge">{alert.kind}</span>
        {alert.sim && <span className="sim-tag">SIM</span>} {alert.message}
      </div>
      <div className="muted">
        {[alert.flight_id, alert.segment_id].filter(Boolean).join(" · ")} {formatLocalTime(alert.created_at)}
      </div>
      {alert.seen_by ? (
        <div className="muted" data-testid="alert-seen">
          seen by {alert.seen_by}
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

export function AlertsPanel() {
  const q = useAlerts();
  const alerts = [...(q.data ?? [])].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  return (
    <section data-testid="alerts-panel" aria-label="Alerts">
      <h3>
        Alerts <span className="badge" data-testid="unseen-count">{unseenCount(q.data)} unseen</span>
      </h3>
      {q.isError && <p className="err">Alerts unavailable</p>}
      {q.data && alerts.length === 0 && <p className="muted">No alerts.</p>}
      <ul className="log-list">
        {alerts.map((a) => (
          <AlertRow key={a.id} alert={a} />
        ))}
      </ul>
    </section>
  );
}
