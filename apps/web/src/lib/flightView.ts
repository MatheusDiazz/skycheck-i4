import type { Color, Decision, FlightDetail, SegmentStatus } from "../api";
import { COLOR_LABEL } from "./segmentView";
import { formatLocalTime, formatUtcTime } from "./feedAge";

export interface AltView {
  departure_at: string;
  destination: string;
  status: Color;
}

/** "approved for alternative 18:45Z (2:45 PM EDT) to MCO". Never a bare "approved". */
export function approvedAltText(a: { departure_at: string; destination: string }): string {
  return `approved for alternative ${formatUtcTime(a.departure_at)} (${formatLocalTime(a.departure_at)}) to ${a.destination}`;
}

/** Alternative text by flight state: "approved for / airborne on / landed on alternative HH:MMZ (local) to DEST". */
export function altStateText(a: { departure_at: string; destination: string }, state: string): string {
  if (state === "airborne" || state === "landed") {
    const when = `${formatUtcTime(a.departure_at)} (${formatLocalTime(a.departure_at)}) to ${a.destination}`;
    return `${state} on alternative ${when}`;
  }
  return approvedAltText(a);
}

/** Route label for a card: the approved alternative's destination replaces the planned one. */
export function cardRouteLabel(f: { origin: string; destination: string; approved_alternative?: AltView | null }): string {
  return routeLabel({ origin: f.origin, destination: f.approved_alternative?.destination ?? f.destination });
}

/** Undecided and past its departure on the data clock: it was never flown. */
export function departurePassed(
  f: { state: string; departure_at: string; approved_alternative?: AltView | null },
  dataNowMs: number | null,
): boolean {
  return dataNowMs !== null && f.state === "scheduled" && !f.approved_alternative && Date.parse(f.departure_at) < dataNowMs;
}

/** The alternative a flight was approved for, if any. */
export function approvedAlt(f: { approved_alternative?: AltView | null }): AltView | null {
  return f.approved_alternative ?? null;
}

/** Same, for a decision-log row: the flight's own field, else what the server evaluated at decision time. */
export function decisionAlt(d: Decision): AltView | null {
  const fromFlight = approvedAlt(d.snapshot.flight);
  if (fromFlight) return fromFlight;
  const opt = d.snapshot.alternative?.option;
  if (d.request.action !== "hold" && d.request.alternative && opt)
    return { departure_at: opt.departure_at, destination: opt.destination, status: opt.status };
  return null;
}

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
  /** True when this row is the approved alternative's timing and color. */
  fromAlternative?: boolean;
}

/** One row per timing. Missing status is red NO DATA, never green. */
export function etaRows(d: FlightDetail): EtaRow[] {
  const alt = d.flight.approved_alternative;
  if (alt) {
    // Timings and colors of the alternative the flight was approved for, not the original plan.
    return alt.timings.map((t) => {
      const known = alt.segment_colors?.[t.segment_id] !== undefined;
      const color: Color = alt.segment_colors?.[t.segment_id] ?? "red";
      const hit = d.statuses_at_eta.find((s) => s.segment_id === t.segment_id);
      return {
        segmentId: t.segment_id,
        enterAt: t.enter_at,
        exitAt: t.exit_at,
        status: hit && hit.color === color ? hit : null,
        color,
        label: known ? COLOR_LABEL[color] : "NO DATA",
        fromAlternative: true,
      };
    });
  }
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
  return (d.flight.approved_alternative?.timings ?? d.flight.timings).map((t) => t.segment_id);
}
