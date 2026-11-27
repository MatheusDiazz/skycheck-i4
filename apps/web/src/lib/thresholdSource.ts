import type { SegmentStatus } from "../api";

export type SourceKind = "unconfirmed" | "demo" | "confirmed";

export const UNCONFIRMED_HINT = "standard FAA category not yet confirmed against FAA text";
export const DEMO_LABEL = "team demo setting (not an FAA standard)";

export interface SourceView {
  kind: SourceKind;
  /** Visible text. */
  label: string;
  /** Tooltip: explanation plus the raw source string from thresholds.py. */
  title: string;
  raw: string;
}

/** One place that turns a threshold `source` string from the API into what the UI shows. */
export function describeSource(source: string): SourceView {
  if (/CONFIRM/i.test(source))
    return { kind: "unconfirmed", label: "UNCONFIRMED", title: `${UNCONFIRMED_HINT} (source: ${source})`, raw: source };
  if (/TEAM DEMO SETTING/i.test(source))
    return { kind: "demo", label: DEMO_LABEL, title: `${DEMO_LABEL} (source: ${source})`, raw: source };
  return { kind: "confirmed", label: source, title: source, raw: source };
}

/** Distinct threshold sources across statuses, unconfirmed first, then demo, then the rest. */
export function sourcesInUse(statuses: SegmentStatus[] | undefined): string[] {
  const set = new Set<string>();
  for (const s of statuses ?? []) for (const h of s.hits ?? []) if (h.threshold_source) set.add(h.threshold_source);
  const rank = (x: string) => ({ unconfirmed: 0, demo: 1, confirmed: 2 })[describeSource(x).kind];
  return [...set].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}
