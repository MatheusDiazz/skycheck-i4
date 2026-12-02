import type { Color, CycleResult, Fact, RuleHit, SegmentInfo, SegmentStatus, StationObs } from "../api";
import { formatAge } from "./feedAge";

/** Colorblind-safe (Okabe-Ito based). Color is never the only cue: see `COLOR_LABEL`, icons and dashes. */
export const COLOR_HEX: Record<Color, string> = { green: "#009e73", yellow: "#f0b400", red: "#d55e00" };
export const COLOR_LABEL: Record<Color, string> = { green: "GO", yellow: "CAUTION", red: "NO-GO" };
export const COLOR_ICON: Record<Color, string> = { green: "●", yellow: "◆", red: "▲" };
/** Line dash arrays: solid / dashed / dotted. */
export const COLOR_DASH: Record<Color, number[]> = { green: [1], yellow: [3, 2], red: [1, 1.5] };

export interface SegmentView {
  id: string;
  color: Color;
  label: string;
  /** True when the response had no status for this segment (rendered red). */
  noData: boolean;
  status: SegmentStatus | null;
  info: SegmentInfo | null;
}

/**
 * The UI never computes a color: it shows the API's. A segment with no status
 * (or no cycle at all) is red "no data", never green.
 */
export function segmentView(id: string, cycle: CycleResult | undefined): SegmentView {
  const status = cycle?.statuses?.find((s) => s.segment_id === id) ?? null;
  const info = cycle?.segments?.find((s) => s.segment_id === id) ?? null;
  const color: Color = status?.color ?? "red";
  return {
    id,
    color,
    label: status ? COLOR_LABEL[color] : "NO DATA",
    noData: status === null,
    status,
    info,
  };
}

export function borrowedLabel(stations: string[]): string {
  return `Borrows ${stations.join(", ")} — no station at SunTrax`;
}

export function noForecast(status: SegmentStatus | null): boolean {
  return status !== null && (status.p_below_limits ?? null) === null;
}

export function stationAge(obs: StationObs | undefined, fetchedAtMs: number, nowMs: number): string | null {
  if (!obs || obs.missing || obs.age_s == null) return null;
  return formatAge(obs.age_s + Math.max(0, (nowMs - fetchedAtMs) / 1000));
}

/** raw_refs of the facts a hit cites, de-duplicated, in order. */
export function rawRefsForHit(hit: RuleHit, facts: Fact[]): string[] {
  const out: string[] = [];
  for (const id of hit.fact_ids ?? []) {
    const ref = facts.find((f) => f.id === id)?.raw_ref;
    if (ref && !out.includes(ref)) out.push(ref);
  }
  return out;
}

export function formatValue(v: number | string | null | undefined): string {
  return v === null || v === undefined ? "n/a" : String(v);
}

/** Map features with `state` (color) and `label` from the API statuses; no cycle = every segment red NO DATA. */
export function colorFeatures(
  segments: GeoJSON.FeatureCollection,
  cycle: CycleResult | undefined,
): GeoJSON.FeatureCollection {
  return {
    type: "FeatureCollection",
    features: segments.features.map((f) => {
      const v = segmentView(String(f.properties?.id), cycle);
      return { ...f, properties: { ...f.properties, state: v.color, label: `${f.properties?.id} ${v.label}` } };
    }),
  };
}

export type HitCategory = "data" | "weather" | "forecast" | "traffic";
/** Short tag shown next to a reason. Labels only: the color always comes from the API's hit. */
export const HIT_CATEGORY_LABEL: Record<HitCategory, string> = {
  data: "Missing data",
  weather: "Weather",
  forecast: "Forecast",
  traffic: "Traffic",
};

/**
 * Sorts a rule hit into what kind of reason it is, so missing or stale inputs read differently
 * from an observed hazard. Unknown rule ids fall back to "weather" (shown as-is, never hidden).
 */
export function hitCategory(ruleId: string): HitCategory {
  if (ruleId === "NO_DATA" || ruleId === "NO_PREDICTION" || ruleId === "TRAFFIC_COVERAGE_GAP") return "data";
  if (ruleId.startsWith("TRAFFIC_")) return "traffic";
  if (ruleId.startsWith("P_BELOW_")) return "forecast";
  return "weather";
}
