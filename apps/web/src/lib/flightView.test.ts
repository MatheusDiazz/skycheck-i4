import { describe, expect, it } from "vitest";
import type { FlightDetail } from "../api";
import { formatLocalTime } from "./feedAge";
import { altStateText, cardRouteLabel, departurePassed, approvedAltText, etaRows, flightSegmentIds, orderQueue, routeLabel } from "./flightView";


function detail(id: string, dep: string, state = "scheduled", segs = ["LAL-TPA"], statuses: string[] = segs): FlightDetail {
  return {
    flight: {
      id,
      sim: true,
      route_id: "ORL-TPA",
      origin: "TPA",
      destination: "ORL",
      departure_at: dep,
      cruise_mph: 150,
      cruise_alt_ft: 2000,
      timings: segs.map((segment_id) => ({ segment_id, enter_at: "2026-07-01T18:00:00Z", exit_at: "2026-07-01T18:10:00Z" })),
      status: "green",
      state,
    },
    statuses_at_eta: statuses.map((s) => ({ segment_id: s, color: "green" })),
  } as unknown as FlightDetail;
}

describe("routeLabel", () => {
  it("uses origin and destination from the API", () => {
    expect(routeLabel({ origin: "TPA", destination: "ORL" })).toBe("TPA → ORL");
    expect(routeLabel({ origin: "ORL", destination: "TPA" })).toBe("ORL → TPA");
  });
});

describe("orderQueue", () => {
  it("sorts by departure and moves landed to the bottom", () => {
    const q = orderQueue([
      detail("SIM-3", "2026-07-01T20:00:00Z"),
      detail("SIM-1", "2026-07-01T15:00:00Z", "landed"),
      detail("SIM-2", "2026-07-01T18:00:00Z"),
    ]);
    expect(q.active.map((d) => d.flight.id)).toEqual(["SIM-2", "SIM-3"]);
    expect(q.landed.map((d) => d.flight.id)).toEqual(["SIM-1"]);
  });
});

describe("local time", () => {
  it("shows EDT in summer and EST in winter", () => {
    expect(formatLocalTime("2026-07-01T18:00:00Z")).toBe("2:00 PM EDT");
    expect(formatLocalTime("2026-01-15T18:00:00Z")).toBe("1:00 PM EST");
  });
});

describe("etaRows", () => {
  it("renders a missing status as red NO DATA", () => {
    const rows = etaRows(detail("SIM-1", "2026-07-01T18:00:00Z", "scheduled", ["LAL-TPA", "LAL-STX"], ["LAL-TPA"]));
    expect(rows[0]).toMatchObject({ color: "green", label: "GO" });
    expect(rows[1]).toMatchObject({ color: "red", label: "NO DATA", status: null });
  });
});

describe("approved alternative", () => {
  const alt = {
    departure_at: "2026-07-01T18:45:00Z",
    destination: "MCO",
    route_id: "ORL-TPA",
    status: "yellow",
    decision_id: "d1",
    timings: [{ segment_id: "ISM-MCO", enter_at: "2026-07-01T18:50:00Z", exit_at: "2026-07-01T19:00:00Z" }],
    segment_colors: { "ISM-MCO": "yellow" },
  };
  const withAlt = () => {
    const d = detail("SIM-1", "2026-07-01T18:00:00Z", "approved");
    d.flight.approved_alternative = alt as never;
    return d;
  };
  it("text is never a bare 'approved'", () => {
    expect(approvedAltText(alt)).toBe("approved for alternative 18:45Z (2:45 PM EDT) to MCO");
  });
  it("etaRows use the alternative's timings and segment colors", () => {
    const rows = etaRows(withAlt());
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ segmentId: "ISM-MCO", enterAt: alt.timings[0]!.enter_at, color: "yellow", label: "CAUTION" });
    expect(flightSegmentIds(withAlt())).toEqual(["ISM-MCO"]);
  });
  it("a segment missing from the alternative's colors is red NO DATA", () => {
    const d = withAlt();
    d.flight.approved_alternative!.segment_colors = {};
    expect(etaRows(d)[0]).toMatchObject({ color: "red", label: "NO DATA" });
  });
  it("without an alternative nothing changes", () => {
    expect(etaRows(detail("SIM-2", "2026-07-01T18:00:00Z"))[0]?.segmentId).toBe("LAL-TPA");
  });
});

describe("card helpers", () => {
  const alt = { departure_at: "2026-07-01T19:45:00Z", destination: "TPA", status: "green" as const };
  it("altStateText follows the state", () => {
    expect(altStateText(alt, "approved")).toContain("approved for alternative 19:45Z");
    expect(altStateText(alt, "airborne")).toMatch(/^airborne on alternative 19:45Z .* to TPA$/);
    expect(altStateText(alt, "landed")).toMatch(/^landed on alternative/);
  });
  it("cardRouteLabel prefers the alternative's destination", () => {
    expect(cardRouteLabel({ origin: "TPA", destination: "ORL" })).toBe("TPA → ORL");
    expect(cardRouteLabel({ origin: "TPA", destination: "ORL", approved_alternative: alt })).toBe("TPA → TPA");
  });
  it("departurePassed: only scheduled, undecided flights before the data clock", () => {
    const f = { state: "scheduled", departure_at: "2026-07-01T18:00:00Z" };
    const now = Date.parse("2026-07-01T18:00:01Z");
    expect(departurePassed(f, now)).toBe(true);
    expect(departurePassed(f, Date.parse("2026-07-01T17:59:59Z"))).toBe(false);
    expect(departurePassed(f, null)).toBe(false);
    expect(departurePassed({ ...f, state: "approved" }, now)).toBe(false);
    expect(departurePassed({ ...f, state: "held" }, now)).toBe(false);
    expect(departurePassed({ ...f, approved_alternative: alt }, now)).toBe(false);
  });
});
