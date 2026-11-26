import type { FeedStatus } from "../api";
import { anyRed, buildChips, FEED_ORDER, formatAge, formatLocalTime, formatUtcTime } from "./feedAge";

const status = (feed: FeedStatus["feed"], over: Partial<FeedStatus> = {}): FeedStatus => ({
  feed,
  ok: true,
  last_success_at: "2026-01-01T17:00:00Z",
  age_s: 240,
  stale: false,
  error: null,
  ...over,
});
const allFresh = () => FEED_ORDER.map((f) => status(f));

describe("formatAge", () => {
  it.each([
    [0, "<1 min old"],
    [59, "<1 min old"],
    [60, "1 min old"],
    [240, "4 min old"],
    [3600, "60 min old"],
    [7200, "2 h old"],
    [-5, "<1 min old"],
  ])("%d s -> %s", (s, text) => expect(formatAge(s)).toBe(text));
});

describe("time formatting", () => {
  it("shows America/New_York local time and UTC", () => {
    expect(formatLocalTime("2026-07-01T18:05:00Z")).toBe("2:05 PM EDT");
    expect(formatLocalTime("2026-01-01T18:05:00Z")).toBe("1:05 PM EST");
    expect(formatUtcTime("2026-07-01T18:05:00Z")).toBe("18:05Z");
  });
});

describe("buildChips", () => {
  it("is green only for fresh, ok feeds", () => {
    const chips = buildChips({ kind: "data", feeds: allFresh(), fetchedAtMs: 0 }, 0);
    expect(chips.every((c) => !c.red && c.state === "ok")).toBe(true);
    expect(chips[0]?.text).toBe("METAR 4 min old");
    expect(anyRed(chips)).toBe(false);
  });

  it("ticks the age locally since the fetch", () => {
    const chips = buildChips({ kind: "data", feeds: allFresh(), fetchedAtMs: 0 }, 120_000);
    expect(chips[0]?.text).toBe("METAR 6 min old");
  });

  it("503 / network error -> every chip red no data", () => {
    const chips = buildChips({ kind: "error" }, 0);
    expect(chips).toHaveLength(FEED_ORDER.length);
    expect(chips.every((c) => c.red && c.state === "nodata")).toBe(true);
    expect(anyRed(chips)).toBe(true);
  });

  it("stale=true -> that chip red, the others unaffected, bar red", () => {
    const feeds = allFresh().map((f) => (f.feed === "traffic" ? { ...f, stale: true } : f));
    const chips = buildChips({ kind: "data", feeds, fetchedAtMs: 0 }, 0);
    expect(chips.filter((c) => c.red).map((c) => c.feed)).toEqual(["traffic"]);
    expect(chips.find((c) => c.feed === "traffic")?.text).toContain("stale");
    expect(anyRed(chips)).toBe(true);
  });

  it("ok=false is red even if stale=false", () => {
    const feeds = allFresh().map((f) => (f.feed === "metar" ? { ...f, ok: false } : f));
    expect(buildChips({ kind: "data", feeds, fetchedAtMs: 0 }, 0)[0]?.red).toBe(true);
  });

  it("unknown age or a feed missing from the answer is red no data", () => {
    const feeds = allFresh()
      .filter((f) => f.feed !== "cwa")
      .map((f) => (f.feed === "taf" ? { ...f, age_s: null, last_success_at: null } : f));
    const chips = buildChips({ kind: "data", feeds, fetchedAtMs: 0 }, 0);
    expect(chips.find((c) => c.feed === "cwa")).toMatchObject({ red: true, state: "nodata" });
    expect(chips.find((c) => c.feed === "taf")).toMatchObject({ red: true, state: "nodata" });
  });
});
