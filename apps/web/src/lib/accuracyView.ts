import type { AccuracyMetric } from "../api";

/** Format a value in the metric's unit. Ratios show as percent. */
export function formatMetricValue(unit: AccuracyMetric["unit"], v: number | null): string {
  if (v === null) return "n/a";
  const r = (x: number, d: number) => String(Math.round(x * 10 ** d) / 10 ** d);
  switch (unit) {
    case "ratio":
      return `${r(v * 100, 1)}%`;
    case "pct":
      return `${r(v, 1)}%`;
    case "mi":
      return `${r(v, 2)} mi`;
    case "ft":
      return `${r(v, 0)} ft`;
    case "s":
      return `${r(v, 1)} s`;
    case "min":
      return `${r(v, 1)} min`;
    case "count":
      return r(v, 0);
  }
}

/** "≤ 5%" or "≥ 80%" from the metric's direction. */
export function formatTarget(m: AccuracyMetric): string | null {
  if (m.target == null) return null;
  return `${m.better === "lower" ? "≤" : "≥"} ${formatMetricValue(m.unit, m.target)}`;
}

export function formatBaseline(m: AccuracyMetric): string | null {
  if (m.baseline == null) return null;
  const label = m.baseline_label ? ` (${m.baseline_label})` : "";
  return `${formatMetricValue(m.unit, m.baseline)}${label}`;
}

/** Keep the API's order (missed danger first); only lift missed_danger if it is out of place. */
export function orderMetrics(metrics: AccuracyMetric[]): AccuracyMetric[] {
  const i = metrics.findIndex((m) => m.name.startsWith("missed_danger"));
  if (i <= 0) return metrics;
  return [metrics[i]!, ...metrics.slice(0, i), ...metrics.slice(i + 1)];
}

export function setSizeText(n: number | null): string {
  return n === null ? "set size unknown" : `${n} cases`;
}
