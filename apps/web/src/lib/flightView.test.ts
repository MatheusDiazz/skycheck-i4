import { describe, expect, it } from "vitest";
import type { FlightDetail } from "../api";
import { formatLocalTime } from "./feedAge";
import { etaRows, orderQueue, routeLabel } from "./flightView";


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
