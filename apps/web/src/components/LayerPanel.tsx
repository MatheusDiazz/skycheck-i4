import type { CycleResult } from "../api";
import { LAYER_LABELS, useUi, type LayerKey } from "../store/ui";
import { PREDICTION_NOTICE, predictionOnlyAtNow, type Aircraft } from "../lib/traffic";

const ORDER: LayerKey[] = ["storm", "traffic", "airspace", "troutes", "entry_exit", "corridor"];

export function LayerPanel({ cycle, aircraft }: { cycle: CycleResult | undefined; aircraft: Aircraft[] }) {
  const layers = useUi((s) => s.layers);
  const toggle = useUi((s) => s.toggleLayer);
  const horizon = useUi((s) => s.horizonMin);
  return (
    <div className="layer-panel" aria-label="Map layers" data-testid="layer-panel">
      <h2 className="rail-title">Layers</h2>
      {ORDER.map((k) => (
        <label key={k} className="layer-row">
          <input type="checkbox" checked={layers[k]} onChange={() => toggle(k)} />
          <span className="layer-name">
            {LAYER_LABELS[k]}
            {k === "traffic" && cycle?.traffic_label && (
              <span className="muted" data-testid="traffic-label">
                {" "}
                ({cycle.traffic_label})
              </span>
            )}
          </span>
        </label>
      ))}
      {layers.traffic && predictionOnlyAtNow(horizon) && (
        <div className="notice" role="status" data-testid="traffic-notice">
          {PREDICTION_NOTICE}
        </div>
      )}
      {layers.traffic && (
        <ul className="traffic-list" aria-label="Traffic list" data-testid="traffic-list">
          {aircraft.length === 0 && <li className="muted">No aircraft shown.</li>}
          {aircraft.map((a) => (
            <li key={a.key} data-testid="traffic-item">
              {a.sim && <span className="sim-tag">SIM</span>} {a.callsign}
              {a.alt_ft != null && ` · ${Math.round(a.alt_ft)} ft`}
              {a.heading != null && ` · ${Math.round(a.heading)}°`}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
