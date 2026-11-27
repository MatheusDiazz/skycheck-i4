import { describe, expect, it } from "vitest";
import type { FlightDetail } from "../api";
import { isUsable, maskFlights } from "./liveness";
import { colorFeatures } from "./segmentView";

describe("isUsable", () => {
  const base = { hasData: true, isError: false, dataUpdatedAt: 1_000_000, nowMs: 1_000_000 + 60_000 };
  it("fresh data is usable", () => expect(isUsable(base)).toBe(true));
  it("error after good data is not usable", () => expect(isUsable({ ...base, isError: true })).toBe(false));
  it("no data is not usable", () => expect(isUsable({ ...base, hasData: false })).toBe(false));
  it("older than 15 min is not usable; exactly 15 min is", () => {
    expect(isUsable({ ...base, nowMs: 1_000_000 + 15 * 60_000 })).toBe(true);
    expect(isUsable({ ...base, nowMs: 1_000_000 + 15 * 60_000 + 1 })).toBe(false);
  });
});

const flight = {
  flight: { id: "SIM-1", status: "green", timings: [{ segment_id: "LAL-TPA" }] },
  statuses_at_eta: [{ segment_id: "LAL-TPA", color: "green" }],
} as unknown as FlightDetail;

describe("maskFlights", () => {
  it("passes through when usable", () => expect(maskFlights([flight], true)?.[0]?.flight.status).toBe("green"));
  it("turns every flight red with no ETA statuses when not usable", () => {
    const m = maskFlights([flight], false)?.[0];
    expect(m?.flight.status).toBe("red");
    expect(m?.statuses_at_eta).toEqual([]);
  });
});

describe("colorFeatures", () => {
  const segs: GeoJSON.FeatureCollection = {
    type: "FeatureCollection",
    features: [{ type: "Feature", geometry: { type: "LineString", coordinates: [] }, properties: { id: "LAL-TPA" } }],
  };
  it("is red NO DATA without a cycle", () => {
    expect(colorFeatures(segs, undefined).features[0]?.properties).toMatchObject({
      state: "red",
      label: "LAL-TPA NO DATA",
    });
  });
  it("uses the API color with a cycle", () => {
    const cycle = { statuses: [{ segment_id: "LAL-TPA", color: "green" }], segments: [] } as never;
    expect(colorFeatures(segs, cycle).features[0]?.properties?.state).toBe("green");
  });
});
