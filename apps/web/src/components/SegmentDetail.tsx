import { useEffect, useState } from "react";
import type { CycleResult, Fact, SegmentStatus } from "../api";
import { useRaw } from "../hooks/useCycle";
import { PirepItems } from "./PirepList";
import { pirepsForSegment } from "../lib/pirepView";
import { formatLocalTime } from "../lib/feedAge";
import { predictionText } from "../lib/horizon";
import {
  COLOR_ICON,
  borrowedLabel,
  formatValue,
  noForecast,
  rawRefsForHit,
  segmentView,
  sourceBadge,
  stationAge,
} from "../lib/segmentView";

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
    <ul data-testid="hits">
      {status?.hits?.map((h, i) => {
        const badge = sourceBadge(h.threshold_source);
        const refs = rawRefsForHit(h, facts);
        return (
          <li key={`${h.rule_id}-${i}`}>
            <span className={`color-chip color-${h.color}`}>
              {COLOR_ICON[h.color]} {h.rule_id}
            </span>{" "}
            {h.message}
            <div className="muted">
              observed {formatValue(h.observed)} · threshold {formatValue(h.threshold)} · source{" "}
              {h.threshold_source}
              {badge && <span className="badge">{badge}</span>}
            </div>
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
  const [nowMs, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 15_000);
    return () => clearInterval(t);
  }, []);

  const v = segmentView(segmentId, cycle);
  const facts = cycle?.facts ?? [];
  const trafficHits = (v.status?.hits ?? []).filter((h) => h.rule_id.startsWith("TRAFFIC_"));
  const segPireps = pirepsForSegment(cycle?.pireps, segmentId);
  const stationIds = v.status?.stations ?? v.info?.stations ?? [];
  const missing = v.status?.missing_stations ?? [];
  const borrowed = v.status?.borrowed_station ?? v.info?.borrowed_station ?? false;

  return (
    <aside className="seg-detail" data-testid="segment-detail" aria-label={`Segment ${segmentId} detail`}>
      <header>
        <h2>{segmentId}</h2>
        <span className={`color-chip color-${v.color}`} data-testid="segment-chip">
          <span aria-hidden="true">{COLOR_ICON[v.color]} </span>
          {v.label}
        </span>
        {atLabel && (
          <span className="muted" data-testid="segment-at">
            at {atLabel}
          </span>
        )}
        <button type="button" onClick={onClose} aria-label="Close segment detail">
          ×
        </button>
      </header>

      {v.status && (
        <p className="muted">
          Valid {formatLocalTime(v.status.valid_at)} · weather {v.status.weather_color} · traffic{" "}
          {v.status.traffic_color}
        </p>
      )}
      {v.noData && <p className="err">No data: no status for this segment, treated as red.</p>}

      {borrowed && (
        <p className="borrowed" data-testid="borrowed-flag">
          {borrowedLabel(stationIds)}
        </p>
      )}

      <h3>Rules that fired</h3>
      <HitList status={v.status} facts={facts} />

      {trafficHits.length > 0 && (
        <div data-testid="traffic-hits">
          <h3>Traffic</h3>
          <ul>
            {trafficHits.map((h, i) => (
              <li key={i}>
                <span className={`color-chip color-${h.color}`}>
                  {COLOR_ICON[h.color]} {h.rule_id}
                </span>{" "}
                {h.message}
                {h.rule_id !== "TRAFFIC_COVERAGE_GAP" && h.rule_id !== "NO_DATA" && (
                  <div className="muted">
                    alert zone source: {h.threshold_source}
                    {h.threshold_source === "TEAM DEMO SETTING" && " (team demo setting, not an FAA standard)"}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      <h3>PIREPs</h3>
      <PirepItems pireps={segPireps} />

      {v.status && (
        <p className="muted" data-testid={noForecast(v.status) ? "no-forecast" : "prediction"}>
          {predictionText(v.status, facts)}
          {noForecast(v.status) && !facts.some((f) => f.kind === "prediction") && ": this segment cannot be green."}
        </p>
      )}

      <h3>Stations</h3>
      <ul data-testid="stations">
        {stationIds.map((id) => {
          const obs = cycle?.stations?.find((s) => s.icao === id);
          const isMissing = missing.includes(id) || !obs || obs.missing;
          const age = stationAge(obs, fetchedAtMs, nowMs);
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
    </aside>
  );
}
