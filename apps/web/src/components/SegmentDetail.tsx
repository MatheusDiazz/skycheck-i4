import { useEffect, useState } from "react";
import type { CycleResult, Fact, SegmentStatus } from "../api";
import { useInspectionWallTime } from "../hooks/useInspection";
import { useRaw } from "../hooks/useCycle";
import { ThresholdSource } from "./ThresholdSource";
import { PirepItems } from "./PirepList";
import { pirepsForSegment } from "../lib/pirepView";
import { formatLocalTime } from "../lib/feedAge";
import { localizeZulu, predictionText } from "../lib/horizon";
import {
  COLOR_ICON,
  COLOR_LABEL,
  borrowedLabel,
  formatValue,
  noForecast,
  rawRefsForHit,
  segmentView,
  stationAge,
} from "../lib/segmentView";

const ruleTitles: Record<string, string> = {
  VIS_LT_3: "Visibility below minimum",
  VIS_3_5: "Reduced visibility",
  CEIL_LT_1000: "Ceiling below minimum",
  CEIL_1000_3000: "Low ceiling",
  TS_WITHIN_20: "Nearby thunderstorm",
  P_BELOW_GT_30: "Forecast weather caution",
  P_BELOW_GT_60: "Forecast weather below limits",
  TRAFFIC_IN_ZONE: "Predicted traffic conflict",
  TRAFFIC_NEAR: "Nearby traffic advisory",
  TRAFFIC_COVERAGE_GAP: "Traffic coverage gap",
  NO_DATA: "Data unavailable",
  NO_PREDICTION: "Forecast unavailable",
};

function RawViewer({ refId }: { refId: string }) {
  const [open, setOpen] = useState(false);
  const q = useRaw(open ? refId : null);
  return (
    <span className="raw">
      <button type="button" className="link" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        raw {refId}
      </button>
      {open && q.isPending && <span> loading…</span>}
      {open && q.isError && <span className="err"> raw report unavailable</span>}
      {open && q.data && <pre data-testid="raw-payload">{q.data.payload}</pre>}
    </span>
  );
}

export function HitList({ status, facts }: { status: SegmentStatus | null; facts: Fact[] }) {
  if ((status?.hits ?? []).length === 0) return <p className="muted">None.</p>;
  return (
    <ul className="segment-rules" data-testid="hits">
      {status?.hits?.map((h, i) => {
        const refs = rawRefsForHit(h, facts);
        const traffic = h.rule_id === "TRAFFIC_IN_ZONE" ? facts.find(
          (fact) => fact.kind === "traffic" && h.fact_ids?.includes(fact.id),
        ) : undefined;
        const radius = traffic?.values.uncertainty_radius_mi;
        const zone = traffic?.values.alert_lateral_mi;
        const coverage = h.rule_id === "TRAFFIC_COVERAGE_GAP";
        const conflict = h.rule_id === "TRAFFIC_IN_ZONE" || h.rule_id === "TRAFFIC_NEAR";
        const unit = coverage ? " s" : conflict || h.rule_id.startsWith("VIS_") ? " mi" : h.rule_id.startsWith("CEIL_") ? " ft" : "";
        return (
          <li className="segment-rule" key={`${h.rule_id}-${i}`}>
            <div className="segment-rule-heading">
              <strong>{ruleTitles[h.rule_id] ?? h.rule_id}</strong>
              <span className={`color-chip color-${h.color}`}>
                <span aria-hidden="true">{COLOR_ICON[h.color]} </span>{COLOR_LABEL[h.color]}
              </span>
            </div>
            <p>{status ? localizeZulu(h.message, status.valid_at) : h.message}</p>
            {typeof radius === "number" && typeof zone === "number" && (
              <p className="rule-uncertainty">
                Horizontal limit uses the {zone} mi base zone plus {radius} mi of position uncertainty.
              </p>
            )}
            <dl className="rule-comparison">
              <div><dt>{conflict ? "Predicted separation" : coverage ? "Snapshot age" : "Observed"}</dt><dd>{formatValue(h.observed)}{h.observed == null ? "" : unit}</dd></div>
              <div><dt>{conflict ? "Base alert zone" : "Threshold"}</dt><dd>{formatValue(h.threshold)}{h.threshold == null ? "" : unit}</dd></div>
            </dl>
            <div className="muted rule-source">Source <ThresholdSource source={h.threshold_source} /></div>
            {refs.map((r) => (
              <RawViewer key={r} refId={r} />
            ))}
          </li>
        );
      })}
    </ul>
  );
}

export function SegmentDetail({
  segmentId,
  cycle,
  fetchedAtMs,
  onClose,
  atLabel,
}: {
  segmentId: string;
  cycle: CycleResult | undefined;
  fetchedAtMs: number;
  onClose: () => void;
  /** e.g. "+1 h · 2:30 PM EDT": the slider time these colors describe. */
  atLabel?: string;
}) {
  const inspectionTime = useInspectionWallTime();
  const [nowMs, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 15_000);
    return () => clearInterval(t);
  }, []);

  const v = segmentView(segmentId, cycle);
  const facts = cycle?.facts ?? [];
  const segPireps = pirepsForSegment(cycle?.pireps, segmentId);
  const stationIds = v.status?.stations ?? v.info?.stations ?? [];
  const missing = v.status?.missing_stations ?? [];
  const borrowed = v.status?.borrowed_station ?? v.info?.borrowed_station ?? false;

  return (
    <aside className="seg-detail" data-testid="segment-detail" aria-label={`Segment ${segmentId} detail`}>
      <header>
        <div className="segment-title">
          <h2>{segmentId}</h2>
          {atLabel && (
            <span className="muted" data-testid="segment-at">
              {atLabel}
            </span>
          )}
        </div>
        <span className={`color-chip color-${v.color}`} data-testid="segment-chip">
          <span aria-hidden="true">{COLOR_ICON[v.color]} </span>
          {v.label}
        </span>
        <button type="button" onClick={onClose} aria-label="Close segment detail">
          ×
        </button>
      </header>

      {v.status && (
        <dl className="segment-overview">
          <div><dt>Weather</dt><dd className={`color-chip color-${v.status.weather_color}`}>{COLOR_LABEL[v.status.weather_color]}</dd></div>
          <div><dt>Traffic</dt><dd className={`color-chip color-${v.status.traffic_color}`}>{COLOR_LABEL[v.status.traffic_color]}</dd></div>
        </dl>
      )}
      {v.noData && <p className="err">No data: no status for this segment, treated as red.</p>}

      {borrowed && (
        <p className="borrowed" data-testid="borrowed-flag">
          {borrowedLabel(stationIds)}
        </p>
      )}

      <h3>Rules that fired</h3>
      <HitList status={v.status} facts={facts} />

      {v.status && (
        <section className="segment-evidence">
          <h3>Weather forecast</h3>
          <p className="muted" data-testid={noForecast(v.status) ? "no-forecast" : "prediction"}>
            {predictionText(v.status, facts)}
            {noForecast(v.status) && !facts.some((f) => f.kind === "prediction") && ": this segment cannot be green."}
          </p>
        </section>
      )}
      <section className="segment-evidence">
        <h3>Weather stations</h3>
        <ul className="segment-stations" data-testid="stations">
          {stationIds.map((id) => {
            const obs = cycle?.stations?.find((s) => s.icao === id);
            const isMissing = missing.includes(id) || !obs || obs.missing;
            const age = stationAge(obs, fetchedAtMs, inspectionTime ?? nowMs);
            return (
              <li key={id} data-missing={isMissing}>
                <strong>{id}</strong>{" "}
                {isMissing ? (
                  <span className="err">▲ missing</span>
                ) : (
                  <span>
                    {obs?.observed_at && <>{formatLocalTime(obs.observed_at)}, </>}
                    {age} · vis {obs?.visibility_mi ?? "n/a"} mi · ceiling{" "}
                    {obs?.ceiling_ft == null ? (obs?.sky_reported ? "none" : "n/a") : `${obs.ceiling_ft} ft`} · wx{" "}
                    {obs?.present_weather?.length ? obs.present_weather.join(" ") : "none"}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      </section>
      <section className="segment-evidence">
        <h3>Pilot reports</h3>
        <PirepItems pireps={segPireps} />
      </section>
    </aside>
  );
}
