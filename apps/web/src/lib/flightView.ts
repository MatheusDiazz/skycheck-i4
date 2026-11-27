import type { Color, FlightDetail, FlightSegmentTiming, SegmentStatus } from "../api";
import { COLOR_LABEL } from "./segmentView";

/** Route endpoint code -> corridor waypoint idents it covers. */
const ENDPOINTS: Record<string, string[]> = {
  ORL: ["ISM", "MCO"],
  SPC: ["MLB", "TIX"],
  TPA: ["TPA"],
  STX: ["STX"],
};

const touches = (segmentId: string, code: string): boolean => {
  const idents = ENDPOINTS[code] ?? [code];
  return segmentId.split("-").some((p) => idents.includes(p));
};

/**
 * "TPA → ORL" from route_id "ORL-TPA" (listed in forward order) and the
 * flight's first/last segment. Segment ids are undirected, so direction is
 * inferred from which end of the route the flight starts at.
 */
export function routeLabel(routeId: string, timings: FlightSegmentTiming[]): string {
  const [a, b] = routeId.split("-");
  if (!a || !b || timings.length === 0) return routeId.replace("-", " → ");
  const first = timings[0]?.segment_id ?? "";
  const last = timings[timings.length - 1]?.segment_id ?? "";
  const f = { a: touches(first, a), b: touches(first, b) };
  const l = { a: touches(last, a), b: touches(last, b) };
  let reversed = false;
  if (f.b && !f.a) reversed = true;
  else if (f.a && !f.b) reversed = false;
  else if (l.a && !l.b) reversed = true;
  return reversed ? `${b} → ${a}` : `${a} → ${b}`;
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
