import type { FeedStatus } from "../api";
import { anyRed, buildChips, FEED_ORDER, formatAge, formatLocalTime, formatUtcTime } from "./feedAge";

/** Wall clock 0 is T0 on the data clock. */
const T0 = Date.parse("2026-01-01T17:04:00Z");
const status = (feed: FeedStatus["feed"], over: Partial<FeedStatus> = {}): FeedStatus => ({
  feed,
  ok: true,
  last_success_at: new Date(T0 - 240_000).toISOString(),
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

describe("client-side age limits (hung refetch safety net)", () => {
  // traffic reported 300 s old by the server; local time adds to it
  const feeds300 = () =>
    allFresh().map((f) =>
      f.feed === "traffic" ? { ...f, age_s: 300, last_success_at: new Date(T0 - 300_000).toISOString() } : f,
    );
  const at = (nowMs: number) => buildChips({ kind: "data", feeds: feeds300(), fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, nowMs);

  it("traffic goes red once its local age passes 360 s, others stay ok", () => {
    const chips = at(61_000); // 300 s server age + 61 s = 361 s
    expect(chips.find((c) => c.feed === "traffic")?.red).toBe(true);
    expect(chips.find((c) => c.feed === "metar")?.red).toBe(false);
  });

  it("traffic is still ok at exactly 360 s", () => {
    expect(at(60_000).find((c) => c.feed === "traffic")?.red).toBe(false);
  });

  it("other feeds go red past 15 min of local age", () => {
    // The server's per-feed `stale` flag is authoritative; only the hung-refetch net applies.
    const chips = (now: number) => buildChips({ kind: "data", feeds: allFresh(), fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, now);
    expect(chips(120_000).find((c) => c.feed === "metar")?.red).toBe(false);
    expect(chips(121_000).find((c) => c.feed === "metar")?.red).toBe(true);
  });

  it("everything is red when the data is older than 2x the refetch interval", () => {
    const feeds = allFresh().map((f) => ({ ...f, age_s: 0, last_success_at: new Date(T0).toISOString() }));
    const chips = (now: number) => buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, now);
    expect(anyRed(chips(120_000))).toBe(false);
    expect(chips(120_001).every((c) => c.red)).toBe(true);
  });
});

describe("buildChips", () => {
  it("is green only for fresh, ok feeds", () => {
    const chips = buildChips({ kind: "data", feeds: allFresh(), fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0);
    expect(chips.every((c) => !c.red && c.state === "ok")).toBe(true);
    expect(chips[0]?.text).toBe("METAR 4 min old");
    expect(anyRed(chips)).toBe(false);
  });

  it("ticks the age locally since the fetch", () => {
    const chips = buildChips({ kind: "data", feeds: allFresh(), fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 120_000);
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
    const chips = buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0);
    expect(chips.filter((c) => c.red).map((c) => c.feed)).toEqual(["traffic"]);
    expect(chips.find((c) => c.feed === "traffic")?.text).toContain("stale");
    expect(anyRed(chips)).toBe(true);
  });

  it("ok=false is red even if stale=false", () => {
    const feeds = allFresh().map((f) => (f.feed === "metar" ? { ...f, ok: false } : f));
    expect(buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0)[0]?.red).toBe(true);
  });

  it("unknown age or a feed missing from the answer is red no data", () => {
    const feeds = allFresh()
      .filter((f) => f.feed !== "cwa")
      .map((f) => (f.feed === "taf" ? { ...f, age_s: null, last_success_at: null } : f));
    const chips = buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0);
    expect(chips.find((c) => c.feed === "cwa")).toMatchObject({ red: true, state: "nodata" });
    expect(chips.find((c) => c.feed === "taf")).toMatchObject({ red: true, state: "nodata" });
  });

  it("ignores the server age_s: a chip with an old time never reads <1 min", () => {
    const feeds = allFresh().map((f) =>
      f.feed === "gairmet"
        ? { ...f, age_s: 10, stale: true, last_success_at: new Date(T0 - 3 * 3600_000).toISOString() }
        : f,
    );
    const g = buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0).find((c) => c.feed === "gairmet");
    expect(g?.text).toBe("GAIRMET 3 h old (stale)");
    expect(g?.red).toBe(true);
  });

  it("is not red for age alone when the server says stale=false", () => {
    const feeds = allFresh().map((f) =>
      f.feed === "gairmet" ? { ...f, last_success_at: new Date(T0 - 3 * 3600_000).toISOString() } : f,
    );
    const g = buildChips({ kind: "data", feeds, fetchedAtMs: 0, clock: { atFetchMs: T0, speed: 1 } }, 0).find((c) => c.feed === "gairmet");
    expect(g?.red).toBe(false);
  });

  it("replay clock runs at replay speed between refetches; never-succeeded is no data", () => {
    const feeds = allFresh().map((f) =>
      f.feed === "cwa" ? { ...f, ok: false, last_success_at: null, age_s: null } : f,
    );
    const chips = buildChips({ kind: "data", feeds, fetchedAtMs: 1000, clock: { atFetchMs: T0, speed: 10 } }, 7000);
    expect(chips[0]?.text).toBe("METAR 5 min old"); // 240 s + 6 s * 10
    expect(chips.find((c) => c.feed === "cwa")).toMatchObject({ state: "nodata", red: true, text: "CWA no data" });
  });
});
