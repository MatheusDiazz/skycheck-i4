import { useState } from "react";
import { useAlerts } from "../hooks/useM4";
import { AlertsPanel, unseenCount } from "./AlertsPanel";
import { DecisionLog } from "./DecisionLog";

export function LogTabs({ flightId }: { flightId: string | null }) {
  const [tab, setTab] = useState<"alerts" | "log">("alerts");
  const alerts = useAlerts();
  const n = unseenCount(alerts.data);
  return (
    <section className="log-tabs" aria-label="Alerts and decision log">
      <div role="tablist">
        <button type="button" role="tab" aria-selected={tab === "alerts"} onClick={() => setTab("alerts")} data-testid="tab-alerts">
          Alerts{n > 0 ? ` (${n})` : ""}
        </button>
        <button type="button" role="tab" aria-selected={tab === "log"} onClick={() => setTab("log")} data-testid="tab-log">
          Decision log
        </button>
      </div>
      {tab === "alerts" ? <AlertsPanel key={flightId} flightId={flightId} /> : <DecisionLog />}
    </section>
  );
}
