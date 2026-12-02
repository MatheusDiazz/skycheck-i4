import { describe, expect, it } from "vitest";
import type { BriefingView, Fact, RosterUser } from "../api";
import { actionButtons, canSubmit, factMap, newestFactAge, supervisorChoices, tagLabel } from "./decisionView";

const view = (allowed: BriefingView["allowed_actions"]): BriefingView =>
  ({ allowed_actions: allowed, approve_needs_reason: false }) as BriefingView;
const dispatcher: RosterUser = { name: "Dana", role: "dispatcher" };
const roster: RosterUser[] = [
  dispatcher,
  { name: "Sam", role: "supervisor" },
  { name: "Lee", role: "supervisor" },
];
const fact = (id: string, kind: Fact["kind"], observed_at: string): Fact => ({
  id,
  kind,
  text: "t",
  values: {},
  source: "s",
  observed_at,
  sim: false,
});

describe("actionButtons", () => {
  it("shows exactly what allowed_actions lists", () => {
    expect(actionButtons(view(["approve", "hold"])).map((b) => b.action)).toEqual(["approve", "hold"]);
    expect(actionButtons(view(["hold", "override_approve"])).map((b) => b.label)).toEqual([
      "No-go · Hold",
      "Go override · Supervisor",
    ]);
    expect(actionButtons(undefined)).toEqual([]);
  });
});

describe("canSubmit", () => {
  const base = { reason: "", holdCode: "" as const, confirmer: "", user: dispatcher, needsReason: false };
  it("green approve needs no reason; yellow needs a non-blank one", () => {
    expect(canSubmit({ ...base, action: "approve" })).toBe(true);
    expect(canSubmit({ ...base, action: "approve", needsReason: true })).toBe(false);
    expect(canSubmit({ ...base, action: "approve", needsReason: true, reason: "   " })).toBe(false);
    expect(canSubmit({ ...base, action: "approve", needsReason: true, reason: "gust front passed" })).toBe(true);
  });
  it("hold needs a reason code", () => {
    expect(canSubmit({ ...base, action: "hold" })).toBe(false);
    expect(canSubmit({ ...base, action: "hold", holdCode: "traffic" })).toBe(true);
  });
  it("override needs a reason and a supervisor other than the user", () => {
    const o = { ...base, action: "override_approve" as const };
    expect(canSubmit({ ...o, reason: "why" })).toBe(false);
    expect(canSubmit({ ...o, confirmer: "Sam" })).toBe(false);
    expect(canSubmit({ ...o, reason: "why", confirmer: "Sam" })).toBe(true);
    expect(canSubmit({ ...o, reason: "why", confirmer: "Dana" })).toBe(false);
  });
  it("nothing is allowed without a user", () => {
    expect(canSubmit({ ...base, action: "approve", user: null })).toBe(false);
  });
});

describe("supervisorChoices", () => {
  it("lists supervisors other than the current user", () => {
    expect(supervisorChoices(roster, dispatcher).map((r) => r.name)).toEqual(["Sam", "Lee"]);
    expect(supervisorChoices(roster, { name: "Sam", role: "supervisor" }).map((r) => r.name)).toEqual(["Lee"]);
    expect(supervisorChoices(undefined, null)).toEqual([]);
  });
});

describe("tags and age", () => {
  it("labels tags by kind", () => {
    expect(tagLabel("F-METAR-KLAL-202611241853", fact("F-METAR-KLAL-202611241853", "metar", "x"))).toBe("METAR KLAL");
    expect(tagLabel("F-RULE-1", fact("F-RULE-1", "rule", "x"))).toBe("Rule");
    expect(tagLabel("F-PRED-1", fact("F-PRED-1", "prediction", "x"))).toBe("Model");
    expect(tagLabel("F-X", undefined)).toBe("F-X");
  });
  it("ages the newest cited fact at the briefing time", () => {
    const m = factMap([
      fact("a", "metar", "2026-07-01T17:40:00Z"),
      fact("b", "metar", "2026-07-01T17:48:00Z"),
    ]);
    expect(newestFactAge(["a", "b", "zzz"], m, "2026-07-01T18:00:00Z")?.text).toBe("12 min old");
    expect(newestFactAge(["zzz"], m, "2026-07-01T18:00:00Z")).toBeNull();
  });
});
