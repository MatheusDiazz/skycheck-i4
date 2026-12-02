import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect, type Page } from "@playwright/test";

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));
const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");

const NOW = Date.now();
const iso = (offsetMin: number) => new Date(NOW + offsetMin * 60_000).toISOString();
const feedNames = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"];
const mkFeeds = (over: Record<string, Record<string, unknown>> = {}) =>
  feedNames.map((feed) => ({
    feed,
    ok: true,
    last_success_at: iso(-4),
    age_s: 240,
    stale: false,
    error: null,
    ...over[feed],
  }));
const replayState = {
  mode: "replay",
  date: "2026-07-01",
  now: iso(0),
  speed: 1,
  available_dates: ["2026-07-01"],
};
const cycle = {
  cycle_id: "c1",
  generated_at: iso(0),
  valid_at: iso(0),
  source: "replay",
  feeds: mkFeeds(),
  segments: [],
  stations: [],
  facts: [],
  hazards: [],
  raw: [],
  statuses: [],
};

const DEP = iso(30);
const mkFlight = (id: string, color: string) => ({
  id,
  sim: true,
  route_id: "ORL-TPA",
  origin: "TPA",
  destination: "ORL",
  departure_at: DEP,
  cruise_mph: 150,
  cruise_alt_ft: 2000,
  timings: [{ segment_id: "LAL-TPA", enter_at: DEP, exit_at: iso(40) }],
  status: color,
  state: "scheduled",
});
const mkStatus = (color: string) => ({
  segment_id: "LAL-TPA",
  color,
  weather_color: color,
  traffic_color: "green",
  borrowed_station: false,
  stations: [],
  missing_stations: [],
  p_below_limits: 0.1,
  valid_at: DEP,
  hits: [
    {
      rule_id: "VIS_LT_3",
      color,
      message: "visibility 2 mi, minimum 3 mi",
      observed: 2,
      threshold: 3,
      threshold_source: "FAA VFR/MVFR – CONFIRM",
      fact_ids: [],
    },
  ],
});
const flights = Array.from({ length: 8 }, (_, i) => {
  const color = i === 0 ? "green" : "yellow";
  return { flight: mkFlight(`SIM-${101 + i}`, color), statuses_at_eta: [mkStatus(color)], facts: [] };
});

const metar = {
  id: "F-METAR-KLAL-1",
  kind: "metar",
  text: "KLAL visibility 2 mi",
  values: { visibility_mi: 2 },
  source: "METAR KLAL",
  observed_at: iso(-12),
  raw_ref: "metar:KLAL:1",
  sim: false,
};
const briefingView = (id: string) => ({
  snapshot_sha256: `sha-${id}-0123456789abcdef`,
  allowed_actions: ["approve", "hold"],
  approve_needs_reason: false,
  snapshot: {
    cycle_id: "c1",
    valid_at: DEP,
    flight: mkFlight(id, "green"),
    statuses: [mkStatus("green")],
    facts: [metar],
    briefing: {
      flight_id: id,
      generated_at: iso(-1),
      sentences: [{ text: "Visibility at KLAL is 2 miles.", fact_ids: [metar.id] }],
      facts: [metar],
      fallback: false,
      fallback_reason: null,
      model: "mock",
      sim: true,
    },
  },
});

const isLocal = (url: string) => /^(https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?\/|data:|blob:)/.test(url);

async function setup(page: Page, opts: { feeds?: unknown[]; offline?: boolean; flights?: unknown[] } = {}) {
  const external: string[] = [];
  page.on("request", (r) => {
    if (!isLocal(r.url())) external.push(r.url());
  });
  if (opts.offline) {
    await page.route((u) => !isLocal(u.toString()), (r) => r.abort());
  } else {
    await page.route("https://tiles.openfreemap.org/**", (r) =>
      r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
    );
  }
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: segments }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: opts.feeds ?? mkFeeds() }));
  await page.route("**/api/replay", (r) => r.fulfill({ json: replayState }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/flights", (r) => r.fulfill({ json: opts.flights ?? flights }));
  await page.route("**/api/roster", (r) => r.fulfill({ json: [{ name: "Dana", role: "dispatcher" }] }));
  await page.route("**/api/alerts", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/decisions", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/accuracy", (r) => r.fulfill({ json: { evals: [] } }));
  await page.route("**/api/raw/**", (r) =>
    r.fulfill({ json: { feed: "metar", observed_at: metar.observed_at, payload: "KLAL 2SM BR" } }),
  );
  await page.route("**/api/flights/*/briefing", (r) => {
    const id = new URL(r.request().url()).pathname.split("/")[3] ?? "";
    return r.fulfill({ json: briefingView(id) });
  });
  return external;
}

const card = (page: Page, id: string) => page.getByTestId("flight-card").filter({ hasText: id });

for (const size of [
  { width: 1440, height: 900 },
  { width: 1280, height: 800 },
]) {
  test(`layout ${size.width}x${size.height}: flight panel, map and briefing are in the viewport`, async ({ page }) => {
    await setup(page);
    await page.setViewportSize(size);
    await page.goto("/");
    await expect(page.getByTestId("flight-card")).toHaveCount(8);
    await card(page, "SIM-105").getByRole("button").click();
    await page.getByTestId("generate-briefing").click();
    await expect(page.getByTestId("flight-panel")).toBeInViewport();
    await expect(page.getByTestId("corridor-map")).toBeInViewport({ ratio: 0.5 });
    await expect(page.getByTestId("sentence").first()).toBeInViewport({ ratio: 1 });
    await expect(page.getByTestId("btn-approve")).toBeAttached();
    // the page itself never scrolls; the side columns scroll on their own
    const scrolls = await page.evaluate(() => document.documentElement.scrollHeight <= window.innerHeight + 1);
    expect(scrolls).toBe(true);
    await page.screenshot({ path: `test-results/m10-layout-${size.width}.png` });
  });
}

test("banner, REPLAY badge and SIM tags on every screen, including the accuracy tab and the decision modal", async ({ page }) => {
  await setup(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");
  const everywhere = async () => {
    await expect(page.getByTestId("prototype-banner")).toBeVisible();
    await expect(page.getByTestId("prototype-banner")).toContainText("(SIM)");
    await expect(page.getByTestId("replay-mode-badge")).toBeVisible();
  };
  await everywhere();
  await expect(page.getByTestId("sim-tag").first()).toBeVisible();

  await page.getByTestId("user-picker").selectOption("Dana");
  await card(page, "SIM-101").getByRole("button").click();
  await page.getByTestId("generate-briefing").click();
  await expect(page.getByTestId("flight-panel").getByText("SIM").first()).toBeVisible();
  await page.getByTestId("btn-approve").click();
  await expect(page.getByTestId("decision-modal")).toBeVisible();
  await expect(page.getByTestId("modal-sim-tag")).toBeVisible();
  await everywhere();
  // the banner is not covered by the modal backdrop
  const hit = await page.evaluate(() => {
    const b = document.querySelector('[data-testid="prototype-banner"]')!.getBoundingClientRect();
    return document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2)?.closest('[data-testid="prototype-banner"]') !== null;
  });
  expect(hit).toBe(true);
  await page.getByRole("button", { name: "Cancel" }).click();

  await page.getByTestId("tab-accuracy").click();
  await expect(page.getByTestId("tab-accuracy")).toHaveAttribute("aria-selected", "true");
  await everywhere();
});

test("pause freezes replay data locally and requires a fresh briefing on resume", async ({ page }) => {
  await setup(page);
  await page.clock.install({ time: NOW });
  let updated = false;
  let replayWrites = 0;
  await page.route("**/api/replay", (route) => {
    if (route.request().method() === "POST") replayWrites++;
    return route.fulfill({ json: updated ? { ...replayState, now: iso(12) } : replayState });
  });
  await page.route("**/api/corridor", (route) =>
    route.fulfill({ json: updated ? { ...cycle, valid_at: iso(12) } : cycle }),
  );
  await page.route("**/api/flights", (route) =>
    route.fulfill({ json: updated ? [{ ...flights[0], flight: mkFlight("SIM-101", "red"), statuses_at_eta: [mkStatus("red")] }] : flights }),
  );
  await page.route("**/api/freshness", (route) =>
    route.fulfill({ json: updated ? mkFeeds({ traffic: { stale: true, age_s: 500 } }) : mkFeeds() }),
  );
  await page.route("**/api/alerts", (route) => route.fulfill({ json: [{
    id: "a-inspect", kind: "traffic", flight_id: "SIM-101", segment_id: "LAL-TPA",
    message: updated ? "New traffic warning" : "Original traffic warning",
    created_at: iso(0), fact_ids: [], seen_by: null, seen_at: null, sim: true,
  }] }));
  let finishBriefing!: () => void;
  const holdBriefing = new Promise<void>((resolve) => { finishBriefing = resolve; });
  await page.route("**/api/flights/SIM-101/briefing", async (route) => {
    await holdBriefing;
    return route.fulfill({ json: briefingView("SIM-101") });
  });
  await page.goto("/");
  await page.getByTestId("user-picker").selectOption("Dana");
  await card(page, "SIM-101").getByRole("button").click();
  const inspect = page.getByTestId("replay-inspect");
  await page.getByTestId("generate-briefing").click();
  await expect(inspect).toBeDisabled();
  finishBriefing();
  await expect(page.getByTestId("btn-approve")).toBeEnabled();
  const slider = page.getByTestId("slider-time");
  const before = await slider.innerText();

  await inspect.click();
  const clock = page.getByTestId("replay-clock");
  await expect(clock).toContainText("Paused at");
  const pausedTime = await clock.innerText();
  await expect(page.getByTestId("replay-start")).toBeDisabled();
  await expect(page.getByTestId("btn-approve")).toHaveCount(0);
  await expect(page.getByTestId("generate-briefing")).toHaveCount(0);
  await expect(page.getByTestId("sentence")).toBeVisible();
  const alerts = page.getByTestId("alerts-panel");
  await expect(alerts.getByRole("button", { name: "Seen" })).toBeDisabled();

  updated = true;
  const newFlights = page.waitForResponse((r) => r.url().endsWith("/api/flights") && r.ok());
  await page.clock.fastForward(65_000);
  await newFlights;
  await expect(clock).toHaveText(pausedTime);
  await expect(slider).toHaveText(before);
  await expect(card(page, "SIM-101").getByTestId("flight-chip")).toContainText("GO");
  await expect(page.getByTestId("feed-chip-traffic")).toHaveAttribute("data-state", "ok");
  await expect(alerts).toContainText("Original traffic warning");

  await inspect.click();
  await expect(clock).toContainText("Replay clock");
  await expect(slider).not.toHaveText(before);
  await expect(card(page, "SIM-101").getByTestId("flight-chip")).toContainText("NO-GO");
  await expect(page.getByTestId("feed-chip-traffic")).toHaveAttribute("data-state", "stale");
  await expect(alerts).toContainText("New traffic warning");
  await expect(page.getByTestId("sentence")).toHaveCount(0);
  await expect(page.getByTestId("generate-briefing")).toBeEnabled();
  expect(replayWrites).toBe(0);
});

test("threshold sources: unconfirmed is a badge with a tooltip, never hidden", async ({ page }) => {
  await setup(page);
  await page.goto("/");
  await card(page, "SIM-101").getByRole("button").click();
  const badge = page.getByTestId("hits").first().getByTestId("threshold-source");
  await expect(badge).toHaveText(/UNCONFIRMED/);
  await expect(badge).toHaveAttribute("title", /not yet confirmed against FAA text/);
  await expect(badge).toHaveAttribute("title", /FAA VFR\/MVFR – CONFIRM/);
});

test("a stale feed shows its true age, not <1 min", async ({ page }) => {
  const feeds = mkFeeds({ gairmet: { stale: true, age_s: 5, last_success_at: iso(-190) } });
  await setup(page, { feeds });
  await page.goto("/");
  const chip = page.getByTestId("feed-chip-gairmet");
  await expect(chip).toContainText("3 h old (stale)");
  await expect(chip).not.toContainText("<1 min");
  await expect(page.getByTestId("feed-indicator")).toContainText("Data stale or missing");
  await expect(page.getByTestId("feed-chip-metar")).toContainText("4 min old");
});

test("a feed that never succeeded reads no data (red)", async ({ page }) => {
  const feeds = mkFeeds({ cwa: { ok: false, last_success_at: null, age_s: null, stale: true } });
  await setup(page, { feeds });
  await page.goto("/");
  await expect(page.getByTestId("feed-chip-cwa")).toContainText("CWA no data");
  await expect(page.getByTestId("feed-chip-cwa")).toHaveAttribute("data-state", "nodata");
});

test("offline: with every external request aborted, the app still renders", async ({ page }) => {
  const external = await setup(page, { offline: true });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");
  // remote style fails -> local style after the fallback
  await expect(page.getByTestId("corridor-map")).toHaveAttribute("data-ready", "true", { timeout: 10_000 });
  await expect(page.getByTestId("corridor-map").locator("canvas")).toBeVisible();
  await expect(page.getByTestId("segment-list").locator("li")).toHaveCount(segments.features.length);
  await expect(page.getByTestId("flight-card")).toHaveCount(8);
  await card(page, "SIM-102").getByRole("button").click();
  await page.getByTestId("generate-briefing").click();
  await expect(page.getByTestId("sentence")).toHaveCount(1);
  await expect(page.getByTestId("feed-chip-metar")).toContainText("4 min old");
  await page.screenshot({ path: "test-results/m10-offline.png" });
  expect(external.every((u) => u.startsWith("https://tiles.openfreemap.org/"))).toBe(true);
});

test("offline mode (?offline=1) makes no external request at all", async ({ page }) => {
  const external = await setup(page, { offline: true });
  await page.goto("/?offline=1");
  await expect(page.getByTestId("corridor-map")).toHaveAttribute("data-ready", "true");
  await expect(page.getByTestId("flight-card")).toHaveCount(8);
  expect(external).toEqual([]);
});

test("a flight approved for an alternative says so on the card, the panel and the decision log", async ({ page }) => {
  const alt = {
    departure_at: iso(75),
    destination: "MCO",
    route_id: "ORL-TPA",
    status: "yellow",
    decision_id: "d-alt",
    timings: [{ segment_id: "ISM-MCO", enter_at: iso(80), exit_at: iso(90) }],
    segment_colors: { "ISM-MCO": "yellow" },
  };
  const approved = { ...mkFlight("SIM-101", "red"), state: "approved", approved_alternative: alt };
  const list = [{ flight: approved, statuses_at_eta: [mkStatus("red")], facts: [] }];
  await setup(page, { flights: list });
  await page.route("**/api/decisions", (r) =>
    r.fulfill({
      json: [
        {
          id: "d-alt",
          flight_id: "SIM-101",
          request: { action: "approve", user: "Dana", role: "dispatcher", reason: null },
          created_at: iso(-1),
          snapshot: { ...briefingView("SIM-101").snapshot, flight: approved },
          snapshot_sha256: "a".repeat(64),
        },
      ],
    }),
  );
  await page.goto("/");
  const c = card(page, "SIM-101");
  await expect(c.getByTestId("approved-alt")).toContainText("approved for alternative");
  await expect(c.getByTestId("approved-alt")).toContainText("to MCO");
  await expect(c.getByTestId("flight-chip")).toContainText("CAUTION");
  await expect(c).not.toContainText("scheduled");
  await c.getByRole("button").click();
  await expect(page.getByTestId("panel-approved-alt")).toContainText("to MCO");
  await expect(page.getByTestId("eta-row")).toContainText("ISM-MCO");
  await expect(page.getByTestId("eta-row")).toContainText("CAUTION");
  await page.getByTestId("tab-log").click();
  await expect(page.getByTestId("decision-alt")).toContainText("approved for alternative");
});
