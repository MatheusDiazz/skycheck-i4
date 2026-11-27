import type { PirepView } from "../api";

export interface PirepChip {
  label: string;
  color: "yellow" | "red" | "neutral";
}

/** Status chip text comes from the API's status; the UI never decides what a PIREP does. */
export function pirepChip(p: PirepView): PirepChip {
  switch (p.status) {
    case "applied":
      return { label: `▲ raised ${(p.segment_ids ?? []).join(", ") || "segment"}`, color: "yellow" };
    case "flagged":
      return { label: "⚠ injection suspected: ignored", color: "red" };
    case "dropped":
      return { label: "reader output invalid: ignored", color: "neutral" };
    default:
      return { label: "ignored", color: "neutral" };
  }
}

export const pirepsForSegment = (all: PirepView[] | undefined, segmentId: string): PirepView[] =>
  (all ?? []).filter((p) => (p.segment_ids ?? []).includes(segmentId));

export function pirepSummary(p: PirepView): string {
  const e = p.extraction;
  if (!e) return "no validated fields";
  const parts = [e.hazard, e.severity, e.altitude_ft != null ? `${e.altitude_ft} ft` : null, e.location_ident];
  return parts.filter(Boolean).join(" · ");
}
