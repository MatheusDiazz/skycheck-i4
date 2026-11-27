import { describe, expect, it } from "vitest";
import type { AccuracyMetric, Answer, AlternativeOption, ReplayState } from "../api";
import { formatBaseline, formatMetricValue, formatTarget, orderMetrics } from "./accuracyView";
import { answerView, canAsk, optionToChoice, QUESTION_MAX } from "./qaView";
import { alternativeFor } from "./decisionView";
import { clampSpeed, replayBadgeText, replayNowIso } from "./replayView";

const state = (over: Partial<ReplayState>): ReplayState => ({
  available_dates: ["2026-06-18"],
  date: "2026-06-18",
  mode: "replay",
  now: "2026-06-18T18:00:00Z",
  speed: 5,
  ...over,
});

describe("replay", () => {
  it("badge only in replay mode", () => {
    expect(replayBadgeText(state({}))).toBe("REPLAY 2026-06-18 · 5×");
    expect(replayBadgeText(state({ mode: "live", date: null }))).toBeNull();
    expect(replayBadgeText(undefined)).toBeNull();
  });
  it("speed is capped to 10", () => {
    expect(clampSpeed(50)).toBe(10);
    expect(clampSpeed(0)).toBe(1);
    expect(clampSpeed(NaN)).toBe(1);
  });
  it("replay clock advances at speed", () => {
    expect(replayNowIso(state({ speed: 10 }), 1000, 7000)).toBe("2026-06-18T18:01:00.000Z");
  });
});

const m = (over: Partial<AccuracyMetric>): AccuracyMetric => ({
  baseline: null,
  baseline_label: null,
  better: "lower",
  label: "x",
  met: null,
  name: "x",
  target: null,
  unit: "ratio",
  value: 0.1,
  ...over,
});

describe("accuracy formatting", () => {
  it("ratio shows as percent, other units keep theirs", () => {
    expect(formatMetricValue("ratio", 0.123)).toBe("12.3%");
    expect(formatMetricValue("mi", 1.5)).toBe("1.5 mi");
    expect(formatMetricValue("count", 12)).toBe("12");
    expect(formatMetricValue("ratio", null)).toBe("n/a");
  });
  it("target direction and baseline label", () => {
    expect(formatTarget(m({ target: 0.05 }))).toBe("≤ 5%");
    expect(formatTarget(m({ target: 0.8, better: "higher" }))).toBe("≥ 80%");
    expect(formatBaseline(m({ baseline: 0.2, baseline_label: "persistence" }))).toBe("20% (persistence)");
  });
  it("keeps API order, lifting missed danger to the front if misplaced", () => {
    const list = [m({ name: "brier" }), m({ name: "missed_danger_rate" }), m({ name: "auc" })];
    expect(orderMetrics(list).map((x) => x.name)).toEqual(["missed_danger_rate", "brier", "auc"]);
    const ok = [m({ name: "missed_danger_rate" }), m({ name: "auc" })];
    expect(orderMetrics(ok)).toBe(ok);
  });
});

describe("alternatives and Q&A", () => {
  it("option pre-fills only departure and destination", () => {
    const o = {
      departure_at: "2026-06-18T19:00:00Z",
      destination: "TIX",
      summary: "s",
      status: "green",
      route_id: "ORL-SPC",
      shift_min: 30,
      fact_ids: [],
      timings: [],
    } as AlternativeOption;
    expect(optionToChoice(o)).toEqual({ departure_at: "2026-06-18T19:00:00Z", destination: "TIX" });
  });
  it("question length limit", () => {
    expect(canAsk("")).toBe(false);
    expect(canAsk("ok?")).toBe(true);
    expect(canAsk("a".repeat(QUESTION_MAX + 1))).toBe(false);
  });
  it("fallback answer shows facts and the reason, not sentences", () => {
    const a = { fallback: true, fallback_reason: "number mismatch" } as Answer;
    expect(answerView(a)).toEqual({ mode: "facts", reasonText: "answer could not be verified: number mismatch" });
    expect(answerView({ fallback: false } as Answer).mode).toBe("sentences");
  });
});

describe("alternative only on approve", () => {
  const chosen = { departure_at: "2026-06-18T19:45:00Z", destination: "TPA" };
  it("rides only on an approve made via the alternative button", () => {
    expect(alternativeFor("approve", true, chosen)).toEqual(chosen);
    expect(alternativeFor("approve", false, chosen)).toBeNull();
    expect(alternativeFor("hold", true, chosen)).toBeNull();
    expect(alternativeFor("override_approve", true, chosen)).toBeNull();
    expect(alternativeFor("approve", true, null)).toBeNull();
  });
});

import { whatIfNotComputed } from "./qaView";
describe("whatIfNotComputed", () => {
  it("returns the text of facts whose id ends with -WHATIF-NOT-COMPUTED", () => {
    const facts = [
      { id: "F-X", text: "other" },
      { id: "F-Q1-WHATIF-NOT-COMPUTED", text: "What-if not computed: time out of range" },
    ];
    expect(whatIfNotComputed(facts)).toEqual(["What-if not computed: time out of range"]);
    expect(whatIfNotComputed([])).toEqual([]);
  });
});
