import { describe, expect, it } from "vitest";
import type { CycleResult, Flight, TrafficTrack } from "../api";
import {
  aircraftFromTracks,
  headingDeg,
  predictionOnlyAtNow,
  simPosition,
  stormGeoJson,
  trafficAttribution,
  trafficGeoJson,
  visibleAircraft,
} from "./traffic";
import { DEFAULT_LAYERS, useUi } from "../store/ui";

const t0 = "2026-06-18T18:00:00Z";
const track = (sim: boolean, lat2 = 28.1, lon2 = -81.5): TrafficTrack => ({
  icao24: sim ? "SIM-1" : "abc123",
  callsign: "N123",
  sim,
  source: "adsb.lol",
  observed_at: t0,
  positions: [
    { lat: 28.0, lon: -81.5, alt_ft: 1000, t: t0 },
    { lat: lat2, lon: lon2, alt_ft: 1200, t: t0 },
  ],
  predicted: [{ lat: 28.2, lon: -81.5, alt_ft: 1200, t: t0, radius_mi: 1 }],
});

describe("headingDeg", () => {
  it("is 0 north, 90 east, 180 south, 270 west", () => {
    const h = (a: [number, number], b: [number, number]) =>
      Math.round(headingDeg([{ lat: a[0], lon: a[1] }, { lat: b[0], lon: b[1] }]) as number);
    expect(h([28, -81], [28.1, -81])).toBe(0);
    expect(h([28, -81], [28, -80.9])).toBe(90);
    expect(h([28, -81], [27.9, -81])).toBe(180);
    expect(h([28, -81], [28, -81.1])).toBe(270);
  });
  it("is null with one point or no movement", () => {
    expect(headingDeg([{ lat: 1, lon: 1 }])).toBeNull();
    expect(headingDeg([{ lat: 1, lon: 1 }, { lat: 1, lon: 1 }])).toBeNull();
  });
});

describe("prediction only at Now", () => {
  it("applies to every horizon but Now", () => {
    expect(predictionOnlyAtNow(0)).toBe(false);
    expect([60, 120, 180].every(predictionOnlyAtNow)).toBe(true);
  });
  it("hides real aircraft and predictions at +1 h", () => {
    expect(aircraftFromTracks([track(false)], 60)).toEqual([]);
    expect(aircraftFromTracks([track(false)], 0)).toHaveLength(1);
  });
  it("draws no predicted path for SIM tracks, and paths + circles for real ones", () => {
    const g = trafficGeoJson(aircraftFromTracks([track(false), { ...track(true), icao24: "S" }], 0));
    expect(g.paths.features).toHaveLength(1);
    expect(g.circles.features).toHaveLength(1);
    expect(g.points.features.map((f) => f.properties?.label)).toEqual(["N123 1200 ft", "SIM N123 1200 ft"]);
  });
});

const segments: GeoJSON.FeatureCollection = {
  type: "FeatureCollection",
  features: [
    { type: "Feature", properties: { id: "LAL-TPA" }, geometry: { type: "LineString", coordinates: [[-82, 28], [-83, 28]] } },
    { type: "Feature", properties: { id: "LAL-STX" }, geometry: { type: "LineString", coordinates: [[-82, 28], [-82, 29]] } },
  ],
};
const flight = {
  id: "SIM-9",
  sim: true,
  origin: "TPA",
  destination: "STX",
  cruise_alt_ft: 2000,
  timings: [
    { segment_id: "LAL-TPA", enter_at: "2026-06-18T18:00:00Z", exit_at: "2026-06-18T18:10:00Z" },
    { segment_id: "LAL-STX", enter_at: "2026-06-18T18:10:00Z", exit_at: "2026-06-18T18:20:00Z" },
  ],
} as unknown as Flight;

describe("simPosition", () => {
  it("interpolates along the oriented segments (TPA -> LAL first, then LAL -> STX)", () => {
    const mid1 = simPosition(flight, segments, Date.parse("2026-06-18T18:05:00Z"))!;
    expect(mid1.lon).toBeCloseTo(-82.5);
    expect(Math.round(mid1.heading as number)).toBe(90);
    const mid2 = simPosition(flight, segments, Date.parse("2026-06-18T18:15:00Z"))!;
    expect(mid2.lat).toBeCloseTo(28.5);
    expect(mid2.sim).toBe(true);
  });
  it("is null outside the flight window", () => {
    expect(simPosition(flight, segments, Date.parse("2026-06-18T17:00:00Z"))).toBeNull();
    expect(simPosition(flight, segments, Date.parse("2026-06-18T19:00:00Z"))).toBeNull();
  });
  it("shows SIM taxis at their scheduled position at +1 h, with no real aircraft", () => {
    const cycle = { valid_at: "2026-06-18T17:05:00Z", traffic: [track(false)] } as unknown as CycleResult;
    const a = visibleAircraft(cycle, [flight], segments, 60, 0);
    expect(a.map((x) => x.key)).toEqual(["SIM-9"]);
  });
});

describe("layer toggle state", () => {
  it("has the demo defaults and toggles one layer", () => {
    expect(DEFAULT_LAYERS).toMatchObject({ corridor: true, entry_exit: true, storm: true, traffic: false, airspace: false, troutes: false });
    useUi.getState().toggleLayer("traffic");
    expect(useUi.getState().layers.traffic).toBe(true);
    expect(useUi.getState().layers.storm).toBe(true);
    useUi.getState().toggleLayer("traffic");
  });
});

describe("attribution", () => {
  it("adsb.lol credit when the label names it or replaying", () => {
    expect(trafficAttribution("traffic recorded 18 Jun 2026 (adsb.lol, ODbL)", false)).toEqual({ opensky: true, adsblol: true });
    expect(trafficAttribution(null, false).adsblol).toBe(false);
    expect(trafficAttribution(null, true).adsblol).toBe(true);
  });
});

describe("stormGeoJson", () => {
  it("keeps TS polygons only and TS stations with known positions", () => {
    const cycle = {
      hazards: [
        { feed: "cwa", hazard: "ts", geometry: { type: "Polygon", coordinates: [] } },
        { feed: "cwa", hazard: "turb", geometry: { type: "Polygon", coordinates: [] } },
      ],
      stations: [
        { icao: "KLAL", missing: false, present_weather: ["+TSRA"], sky_reported: true },
        { icao: "KGIF", missing: false, present_weather: ["TS"], sky_reported: true },
        { icao: "KTPA", missing: false, present_weather: ["RA"], sky_reported: true },
      ],
    } as unknown as CycleResult;
    const s = stormGeoJson(cycle, { KLAL: [-82, 28] });
    expect(s.areas.features).toHaveLength(1);
    expect(s.stations.features).toHaveLength(1);
    expect(s.tsStations).toEqual(["KLAL", "KGIF"]);
  });
});
