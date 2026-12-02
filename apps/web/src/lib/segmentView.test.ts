import { describe, expect, it } from "vitest";
import type { CycleResult, SegmentStatus } from "../api";
import { borrowedLabel, hitCategory, noForecast, rawRefsForHit, segmentView, stationAge } from "./segmentView";

const status = (over: Partial<SegmentStatus> = {}): SegmentStatus => ({
  segment_id: "LAL-TPA",
  color: "yellow",
  weather_color: "yellow",
  traffic_color: "green",
  borrowed_station: false,
  stations: ["KLAL"],
  valid_at: "2026-01-01T17:00:00Z",
  ...over,
});
const cycle = (statuses: SegmentStatus[]): CycleResult =>
  ({ segments: [], stations: [], feeds: [], statuses }) as unknown as CycleResult;

describe("segmentView", () => {
  it("uses the API color", () => {
    const v = segmentView("LAL-TPA", cycle([status({ color: "red" })]));
    expect(v.color).toBe("red");
    expect(v.noData).toBe(false);
  });
  it("missing status is red no data", () => {
    const v = segmentView("LAL-TPA", cycle([]));
    expect(v).toMatchObject({ color: "red", noData: true, label: "NO DATA" });
  });
  it("no cycle at all is red no data", () => {
    expect(segmentView("X-Y", undefined).color).toBe("red");
  });
  it("a malformed cycle body is still red", () => {
    expect(segmentView("X-Y", {} as CycleResult).color).toBe("red");
  });
});

describe("helpers", () => {
  it("borrowed label", () => {
    expect(borrowedLabel(["KLAL", "KGIF", "KBOW"])).toBe("Borrows KLAL, KGIF, KBOW — no station at SunTrax");
  });
  it("no forecast", () => {
    expect(noForecast(status({ p_below_limits: null }))).toBe(true);
    expect(noForecast(status())).toBe(true);
    expect(noForecast(status({ p_below_limits: 0.1 }))).toBe(false);
    expect(noForecast(null)).toBe(false);
  });
  it("station age ticks from fetch time", () => {
    const obs = { icao: "KLAL", missing: false, age_s: 600, sky_reported: true } as never;
    expect(stationAge(obs, 0, 120_000)).toBe("12 min old");
    expect(stationAge({ icao: "KLAL", missing: true } as never, 0, 0)).toBeNull();
    expect(stationAge(undefined, 0, 0)).toBeNull();
  });
  it("raw refs de-duplicated", () => {
    const facts = [
      { id: "a", raw_ref: "r1" },
      { id: "b", raw_ref: "r1" },
      { id: "c", raw_ref: null },
    ] as never;
    const hit = { fact_ids: ["a", "b", "c", "zz"] } as never;
    expect(rawRefsForHit(hit, facts)).toEqual(["r1"]);
  });
});

describe("hitCategory", () => {
  it("keeps missing or stale inputs apart from observed hazards", () => {
    expect(hitCategory("NO_DATA")).toBe("data");
    expect(hitCategory("NO_PREDICTION")).toBe("data");
    expect(hitCategory("TRAFFIC_COVERAGE_GAP")).toBe("data");
    expect(hitCategory("TRAFFIC_IN_ZONE")).toBe("traffic");
    expect(hitCategory("TRAFFIC_NEAR")).toBe("traffic");
    expect(hitCategory("P_BELOW_GT_60")).toBe("forecast");
    expect(hitCategory("VIS_LT_3")).toBe("weather");
    expect(hitCategory("TS_WITHIN_20")).toBe("weather");
    expect(hitCategory("SOMETHING_NEW")).toBe("weather");
  });
});
