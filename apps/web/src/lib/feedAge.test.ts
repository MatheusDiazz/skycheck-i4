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

describe("client-side age limits (hung refetch safety net)", () => {
  // traffic reported 300 s old by the server; local time adds to it
  const feeds300 = () =>
    allFresh().map((f) => (f.feed === "traffic" ? { ...f, age_s: 300 } : f));
  const at = (nowMs: number) => buildChips({ kind: "data", feeds: feeds300(), fetchedAtMs: 0 }, nowMs);

  it("traffic goes red once its local age passes 360 s, others stay ok", () => {
    const chips = at(61_000); // 300 s server age + 61 s = 361 s
    expect(chips.find((c) => c.feed === "traffic")?.red).toBe(true);
    expect(chips.find((c) => c.feed === "metar")?.red).toBe(false);
  });

  it("traffic is still ok at exactly 360 s", () => {
    expect(at(60_000).find((c) => c.feed === "traffic")?.red).toBe(false);
  });

  it("other feeds go red past 15 min of local age", () => {
    const feeds = allFresh().map((f) => ({ ...f, age_s: 880 }));
    const chips = (now: number) => buildChips({ kind: "data", feeds, fetchedAtMs: 0 }, now);
    expect(chips(20_000).find((c) => c.feed === "metar")?.red).toBe(false); // 900 s
    expect(chips(21_000).find((c) => c.feed === "metar")?.red).toBe(true); // 901 s
  });

  it("everything is red when the data is older than 2x the refetch interval", () => {
    const feeds = allFresh().map((f) => ({ ...f, age_s: 0 }));
    const chips = (now: number) => buildChips({ kind: "data", feeds, fetchedAtMs: 0 }, now);
    expect(anyRed(chips(120_000))).toBe(false);
    expect(chips(120_001).every((c) => c.red)).toBe(true);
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

describe("server limit per result (ADR 0006: the bar agrees with the map)", () => {
  const REPLAY_TEXT = "9.6 min (6 min + 3.6 min replay recording allowance, TEAM DEMO SETTING)";
  const traffic = (age_s: number, over: Partial<FeedStatus> = {}) =>
    buildChips(
      {
        kind: "data",
        feeds: allFresh().map((f) => (f.feed === "traffic" ? { ...f, age_s, ...over } : f)),
        fetchedAtMs: 0,
      },
      0,
    ).find((c) => c.feed === "traffic");

  it("replay traffic at 400 s is not red and shows the allowance", () => {
    const chip = traffic(400, { max_age_s: 576, limit_text: REPLAY_TEXT });
    expect(chip?.red).toBe(false);
    expect(chip?.limitText).toBe(REPLAY_TEXT);
    expect(traffic(576, { max_age_s: 576 })?.red).toBe(false);
    expect(traffic(577, { max_age_s: 576 })?.red).toBe(true);
  });

  it("live traffic at 400 s is red", () => {
    expect(traffic(400, { max_age_s: 360, limit_text: "6 min" })?.red).toBe(true);
  });

  it("a server limit above the client ceiling is clamped to 576 s", () => {
    expect(traffic(570, { max_age_s: 10_000 })?.red).toBe(false);
    expect(traffic(600, { max_age_s: 10_000 })?.red).toBe(true);
  });

  it.each([0, -1, Number.NaN, Number.POSITIVE_INFINITY, null])(
    "an unusable server limit (%s) falls back to the strict 360 s",
    (max_age_s) => {
      expect(traffic(361, { max_age_s })?.red).toBe(true);
      expect(traffic(360, { max_age_s })?.red).toBe(false);
    },
  );

  it("the server's stale flag still wins over a wide limit", () => {
    expect(traffic(100, { max_age_s: 576, stale: true })?.red).toBe(true);
  });

  it("weather feeds keep 15 min whatever the server sends", () => {
    const chips = buildChips(
      { kind: "data", feeds: allFresh().map((f) => ({ ...f, age_s: 901, max_age_s: 5_000 })), fetchedAtMs: 0 },
      0,
    );
    expect(chips.find((c) => c.feed === "metar")?.red).toBe(true);
  });
});
