import { useEffect, useState } from "react";
import type { CycleResult, Fact, SegmentStatus } from "../api";
import { useRaw } from "../hooks/useCycle";
import { ThresholdSource } from "./ThresholdSource";
import { PirepItems } from "./PirepList";
import { pirepsForSegment } from "../lib/pirepView";
import { formatLocalTime } from "../lib/feedAge";
import { predictionText } from "../lib/horizon";
import type { Color } from "../api";
import {
  COLOR_ICON,
  COLOR_LABEL,
  borrowedLabel,
  HIT_CATEGORY_LABEL,
  formatValue,
  hitCategory,
  noForecast,
  rawRefsForHit,
  segmentView,
  stationAge,
} from "../lib/segmentView";

function RawViewer({ refId }: { refId: string }) {
  const [open, setOpen] = useState(false);
  const q = useRaw(open ? refId : null);
  return (
    <span className="raw">
      <button type="button" className="raw-link" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        raw {refId}
      </button>
      {open && q.isPending && <span className="muted"> loading…</span>}
      {open && q.isError && <span className="err"> raw report unavailable</span>}
      {open && q.data && <pre data-testid="raw-payload">{q.data.payload}</pre>}
    </span>
  );
}

/** Small status chip for the weather / traffic parts of a segment's color. */
function PartChip({ color }: { color: Color }) {
  return (
    <span className={`color-chip chip-sm color-${color}`}>
      <span aria-hidden="true">{COLOR_ICON[color]} </span>
      {COLOR_LABEL[color]}
    </span>
  );
}

/**
 * A segment's reasons. `aligned` lays observed / threshold / source out as labeled columns
 * (segment detail); without it, the compact one-line form used in the flight panel.
 */
export function HitList({ status, facts, aligned = false }: { status: SegmentStatus | null; facts: Fact[]; aligned?: boolean }) {
  if ((status?.hits ?? []).length === 0) return <p className="muted">None.</p>;
  return (
    <ul className="hit-list" data-testid="hits">
      {status?.hits?.map((h, i) => {
        const refs = rawRefsForHit(h, facts);
        const cat = hitCategory(h.rule_id);
        return (
          <li key={`${h.rule_id}-${i}`} className={`hit hit-${h.color} cat-${cat}`}>
            <div className="hit-head">
              <span className={`color-chip color-${h.color}`}>
                {COLOR_ICON[h.color]} {h.rule_id}
              </span>
              <span className={`hit-cat hit-cat-${cat}`}>{HIT_CATEGORY_LABEL[cat]}</span>
            </div>
            <div className="hit-message">{h.message}</div>
            {aligned ? (
              <dl className="hit-grid">
                <div>
                  <dt>Observed</dt>
                  <dd>{formatValue(h.observed)}</dd>
                </div>
                <div>
                  <dt>Threshold</dt>
                  <dd>{formatValue(h.threshold)}</dd>
                </div>
                <div className="hit-grid-source">
                  <dt>Threshold source</dt>
                  <dd>
                    <ThresholdSource source={h.threshold_source} />
                  </dd>
                </div>
              </dl>
            ) : (
            <div className="hit-values">
              <span>
                observed <strong>{formatValue(h.observed)}</strong>
              </span>{" "}
              ·{" "}
              <span>
                threshold <strong>{formatValue(h.threshold)}</strong>
              </span>{" "}
              · <span>source </span>
              <ThresholdSource source={h.threshold_source} />
            </div>
            )}
            {refs.length > 0 && (
              <div className="hit-raw">
                {refs.map((r) => (
                  <RawViewer key={r} refId={r} />
                ))}
              </div>
            )}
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
      {/* Sticky: the title, status and close button stay in view while the details scroll. */}
      <header className="seg-head">
        <div className="seg-title">
          <span className="eyebrow">Segment</span>
          <h2>{segmentId}</h2>
        </div>
        <span className={`color-chip chip-lg color-${v.color}`} data-testid="segment-chip">
          <span aria-hidden="true">{COLOR_ICON[v.color]} </span>
          {v.label}
        </span>
        <button type="button" className="icon-btn seg-close" onClick={onClose} aria-label="Close segment details" title="Close segment details">
          <span aria-hidden="true">×</span>
        </button>
      </header>
      <dl className="seg-meta">
        {atLabel && (
          <div>
            <dt>Shown for</dt>
            <dd data-testid="segment-at">{atLabel}</dd>
          </div>
        )}
        {v.status && (
          <>
            <div>
              <dt>Valid</dt>
              <dd>{formatLocalTime(v.status.valid_at)}</dd>
            </div>
            <div>
              <dt>Weather</dt>
              <dd>
                <PartChip color={v.status.weather_color} />
              </dd>
            </div>
            <div>
              <dt>Traffic</dt>
              <dd>
                <PartChip color={v.status.traffic_color} />
              </dd>
            </div>
          </>
        )}
      </dl>
      {v.noData && <p className="callout callout-red">No data: no status for this segment, treated as red.</p>}

      {borrowed && (
        <p className="borrowed" data-testid="borrowed-flag">
          {borrowedLabel(stationIds)}
        </p>
      )}

      <section className="seg-block">
        <h3>Why {v.label}</h3>
        <HitList status={v.status} facts={facts} aligned />
        {v.status && (
          <p className="seg-forecast" data-testid={noForecast(v.status) ? "no-forecast" : "prediction"}>
            {predictionText(v.status, facts)}
            {noForecast(v.status) && !facts.some((f) => f.kind === "prediction") && ": this segment cannot be green."}
          </p>
        )}
      </section>

      <section className="seg-block">
        <h3>Stations</h3>
        <ul className="station-list" data-testid="stations">
          {stationIds.map((id) => {
            const obs = cycle?.stations?.find((s) => s.icao === id);
            const isMissing = missing.includes(id) || !obs || obs.missing;
            const age = stationAge(obs, fetchedAtMs, nowMs);
            return (
              <li key={id} data-missing={isMissing} className={isMissing ? "station station-missing" : "station"}>
                <strong className="station-id">{id}</strong>{" "}
                {isMissing ? (
                  <span className="err station-gap">▲ missing</span>
                ) : (
                  <>
                    <span className="obs-m">
                      <span className="obs-k">vis</span> {obs?.visibility_mi ?? "n/a"} mi
                    </span>{" "}
                    <span className="obs-m">
                      <span className="obs-k">ceiling</span>{" "}
                      {obs?.ceiling_ft == null ? (obs?.sky_reported ? "none" : "n/a") : `${obs.ceiling_ft} ft`}
                    </span>{" "}
                    <span className="obs-m">
                      <span className="obs-k">wx</span> {obs?.present_weather?.length ? obs.present_weather.join(" ") : "none"}
                    </span>{" "}
                    <span className="obs-time">
                      {obs?.observed_at && <>{formatLocalTime(obs.observed_at)} · </>}
                      {age}
                    </span>
                  </>
                )}
              </li>
            );
          })}
        </ul>
      </section>

      {trafficHits.length > 0 && (
        <section className="seg-block" data-testid="traffic-hits">
          <h3>Traffic</h3>
          <ul className="plain-list">
            {trafficHits.map((h, i) => (
              <li key={i}>
                <span className={`color-chip color-${h.color}`}>
                  {COLOR_ICON[h.color]} {h.rule_id}
                </span>{" "}
                {h.message}
                {h.rule_id !== "TRAFFIC_COVERAGE_GAP" && h.rule_id !== "NO_DATA" && (
                  <div className="muted">
                    alert zone source: <ThresholdSource source={h.threshold_source} />
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}

      <section className="seg-block">
        <h3>PIREPs</h3>
        <PirepItems pireps={segPireps} />
      </section>
    </aside>
  );
}
