import { describe, expect, it } from "vitest";
import type { CycleResult, SegmentStatus } from "../api";
import { cycleAtHorizon, horizonLabel, localizeZulu, predictionText, replayLabel } from "./horizon";
import { segmentView } from "./segmentView";

const st = (color: SegmentStatus["color"], extra: Partial<SegmentStatus> = {}): SegmentStatus =>
  ({
    segment_id: "LAL-TPA",
    color,
    weather_color: color,
    traffic_color: "green",
    borrowed_station: false,
    stations: [],
    missing_stations: [],
    p_below_limits: 0.1,
    valid_at: "2026-06-18T18:10:00Z",
    hits: [],
    ...extra,
  }) as SegmentStatus;

const cycle = {
  cycle_id: "c",
  valid_at: "2026-06-18T17:10:00Z",
  source: "replay",
  replay_date: "2026-06-18",
  feeds: [],
  segments: [],
  stations: [],
  statuses: [st("green")],
  horizons: [{ offset_min: 60, valid_at: "2026-06-18T18:10:00Z", statuses: [st("red")] }],
} as unknown as CycleResult;

describe("horizon", () => {
  it("selects the matching horizon's colors", () => {
    expect(segmentView("LAL-TPA", cycleAtHorizon(cycle, 60)).color).toBe("red");
    expect(segmentView("LAL-TPA", cycleAtHorizon(cycle, 0)).color).toBe("green");
  });
  it("a missing horizon is red NO DATA, never Now's colors", () => {
    const v = segmentView("LAL-TPA", cycleAtHorizon(cycle, 120));
    expect(v.color).toBe("red");
    expect(v.noData).toBe(true);
  });
  it("labels the absolute local time", () => {
    expect(horizonLabel(cycle, 60)).toBe("+1 h · 2:10 PM EDT");
    expect(horizonLabel(cycle, 120)).toBe("+2 h · 3:10 PM EDT");
    expect(horizonLabel(cycle, 0)).toBe("Now · 1:10 PM EDT");
  });
  it("converts Zulu times in the prediction message to local", () => {
    expect(localizeZulu("72% chance of below-limits weather (thunderstorm) at 15:10Z", "2026-06-18T17:10:00Z")).toBe(
      "72% chance of below-limits weather (thunderstorm) at 11:10 AM",
    );
    const s = st("red", {
      hits: [
        {
          rule_id: "P_BELOW_GT_60",
          color: "red",
          message: "72% chance of below-limits weather (thunderstorm) at 19:10Z",
          observed: 72,
          threshold: 60,
          threshold_source: "TEAM DEMO SETTING",
          fact_ids: [],
        },
      ] as SegmentStatus["hits"],
    });
    expect(predictionText(s, [])).toBe("72% chance of below-limits weather (thunderstorm) at 3:10 PM");
  });
  it("null probability: no forecast available vs no model yet", () => {
    const s = st("yellow", { p_below_limits: null });
    expect(predictionText(s, [])).toBe("No forecast model yet");
    const f = [{ kind: "prediction" }] as never;
    expect(predictionText(s, f)).toBe("no forecast available");
  });
  it("replay badge", () => {
    expect(replayLabel(cycle)).toBe("REPLAY: weather of 18 Jun 2026");
    expect(replayLabel({ ...cycle, source: "live" } as CycleResult)).toBeNull();
  });
});
