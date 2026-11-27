import type { SegmentStatus } from "../api";
import { describeSource, sourcesInUse, UNCONFIRMED_HINT } from "./thresholdSource";

describe("describeSource", () => {
  it("CONFIRM -> UNCONFIRMED with the FAA hint and the raw source in the tooltip", () => {
    const v = describeSource("FAA VFR/MVFR – CONFIRM");
    expect(v).toMatchObject({ kind: "unconfirmed", label: "UNCONFIRMED" });
    expect(v.title).toContain(UNCONFIRMED_HINT);
    expect(v.title).toContain("FAA VFR/MVFR – CONFIRM");
  });
  it("TEAM DEMO SETTING is labeled as not an FAA standard", () => {
    expect(describeSource("TEAM DEMO SETTING").label).toBe("team demo setting (not an FAA standard)");
  });
  it("a cited source passes through", () => {
    expect(describeSource("FDOT plan p.26")).toMatchObject({ kind: "confirmed", label: "FDOT plan p.26" });
  });
});

describe("sourcesInUse", () => {
  it("dedupes and lists unconfirmed first", () => {
    const hit = (s: string) => ({ threshold_source: s }) as never;
    const st = [
      { hits: [hit("FDOT plan p.26"), hit("TEAM DEMO SETTING")] },
      { hits: [hit("FAA – CONFIRM"), hit("TEAM DEMO SETTING")] },
    ] as unknown as SegmentStatus[];
    expect(sourcesInUse(st)).toEqual(["FAA – CONFIRM", "TEAM DEMO SETTING", "FDOT plan p.26"]);
    expect(sourcesInUse(undefined)).toEqual([]);
  });
});
