import type { Color, FlightDetail, SegmentStatus } from "../api";
import { COLOR_LABEL } from "./segmentView";

/** "TPA → ORL", straight from the API's origin and destination (never inferred). */
export function routeLabel(f: { origin: string; destination: string }): string {
  return `${f.origin} → ${f.destination}`;
}

export function sortByDeparture(flights: FlightDetail[]): FlightDetail[] {
  return [...flights].sort((x, y) => Date.parse(x.flight.departure_at) - Date.parse(y.flight.departure_at));
}

/** Active flights in departure order, then landed flights (dimmed) in departure order. */
export function orderQueue(flights: FlightDetail[]): { active: FlightDetail[]; landed: FlightDetail[] } {
  const sorted = sortByDeparture(flights);
  return {
    active: sorted.filter((f) => f.flight.state !== "landed"),
    landed: sorted.filter((f) => f.flight.state === "landed"),
  };
}

export interface EtaRow {
  segmentId: string;
  enterAt: string;
  exitAt: string;
  /** Null when the API sent no status for this timing: rendered red NO DATA. */
  status: SegmentStatus | null;
  color: Color;
  label: string;
}

/** One row per timing. Missing status is red NO DATA, never green. */
export function etaRows(d: FlightDetail): EtaRow[] {
  return d.flight.timings.map((t) => {
    const status = d.statuses_at_eta.find((s) => s.segment_id === t.segment_id) ?? null;
    const color: Color = status?.color ?? "red";
    return {
      segmentId: t.segment_id,
      enterAt: t.enter_at,
      exitAt: t.exit_at,
      status,
      color,
      label: status ? COLOR_LABEL[color] : "NO DATA",
    };
  });
}

export function flightSegmentIds(d: FlightDetail): string[] {
  return d.flight.timings.map((t) => t.segment_id);
}
