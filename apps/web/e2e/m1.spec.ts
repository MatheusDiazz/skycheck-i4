import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect, type Page } from "@playwright/test";

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));

const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");
const waypoints = readJson("waypoints.json");
const airports = (waypoints.waypoints as { ident: string; lat: number; lon: number }[]).map((w) => ({
  type: "Feature",
  properties: { ident: w.ident },
  geometry: { type: "Point", coordinates: [w.lon, w.lat] },
}));
const corridorLayer = { type: "FeatureCollection", features: [...segments.features, ...airports] };

const FEEDS = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"];
const freshFeeds = FEEDS.map((feed) => ({
  feed,
  ok: true,
  last_success_at: new Date(Date.now() - 4 * 60_000).toISOString(),
  age_s: 240,
  stale: false,
  error: null,
}));

async function mockBackend(page: Page, freshness: { status: number; body?: unknown }) {
  // No network for the basemap: a blank style still fires "load".
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: corridorLayer }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/replay", (r) =>
    r.fulfill({ json: { mode: "live", date: null, now: new Date().toISOString(), speed: 1, available_dates: [] } }),
  );
  await page.route("**/api/freshness", (r) =>
    r.fulfill({ status: freshness.status, json: freshness.body ?? { detail: "no cycle yet" } }),
  );
}

test("map shell: banner, legend, segments, fresh age label", async ({ page }) => {
  await mockBackend(page, { status: 200, body: freshFeeds });
  await page.goto("/");

  const banner = page.getByTestId("prototype-banner");
  await expect(banner).toBeVisible();
  await expect(banner).toHaveText(
    "Prototype. Not for real flight decisions. Air taxi flights are simulated (SIM).",
  );
  await expect(banner.getByRole("button")).toHaveCount(0);

  const legend = page.getByTestId("legend");
  for (const r of ["ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"]) await expect(legend).toContainText(r);
  await expect(legend).toContainText("borrows KLAL/KGIF/KBOW");

  const list = page.getByTestId("segment-list");
  await expect(list.locator("li")).toHaveCount(segments.features.length);
  await expect(list).toContainText("LAL-TPA");
  const routesToggle = legend.getByText("Routes", { exact: true });
  await routesToggle.click();
  await expect(list).toBeHidden();
  await routesToggle.click();
  await expect(list).toBeVisible();

  const layers = page.getByTestId("layer-panel");
  const corridorToggle = layers.getByRole("checkbox", { name: "Corridor", exact: true });
  await expect(corridorToggle).toBeChecked();
  await layers.getByText("Layers", { exact: true }).click();
  await expect(corridorToggle).toBeHidden();
  await layers.getByText("Layers", { exact: true }).click();
  await expect(corridorToggle).toBeChecked();

  await expect(page.getByTestId("corridor-map").locator("canvas")).toBeVisible();
  await expect(page.getByTestId("corridor-map")).toHaveAttribute("data-ready", "true");

  await expect(page.getByTestId("feed-chip-metar")).toContainText(/METAR \d+ min old/);
  await expect(page.getByTestId("feed-chip-metar")).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("feed-indicator")).toContainText("Feeds fresh");
  await expect(page.getByText("Traffic: OpenSky Network")).toBeVisible();
  await expect(page.getByText(/OpenFreeMap \/ OpenStreetMap contributors/)).toBeVisible();
});

test("a stale feed turns its chip and the bar red", async ({ page }) => {
  const feeds = freshFeeds.map((f) => (f.feed === "traffic" ? { ...f, stale: true, age_s: 9000 } : f));
  await mockBackend(page, { status: 200, body: feeds });
  await page.goto("/");
  await expect(page.getByTestId("feed-chip-traffic")).toHaveAttribute("data-state", "stale");
  await expect(page.getByTestId("feed-chip-metar")).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("feed-indicator")).toContainText("Data stale or missing");
});

test("freshness 503: every chip is red and says no data", async ({ page }) => {
  await mockBackend(page, { status: 503 });
  await page.goto("/");
  for (const feed of FEEDS) {
    const chip = page.getByTestId(`feed-chip-${feed}`);
    await expect(chip).toHaveAttribute("data-state", "nodata");
    await expect(chip).toContainText("no data");
    await expect(chip).toHaveClass(/chip-red/);
  }
  await expect(page.getByTestId("feed-indicator")).toHaveClass(/indicator-red/);
  await page.screenshot({ path: "test-results/m1-503.png" });
});

test("a hung refetch cannot keep chips fresh: they turn red as the clock advances", async ({ page }) => {
  await page.clock.install({ time: new Date() });
  await mockBackend(page, { status: 200, body: freshFeeds });
  let calls = 0;
  // Later routes win: first freshness call answers fresh, every later one hangs.
  await page.route("**/api/freshness", async (route) => {
    calls += 1;
    if (calls === 1) await route.fulfill({ json: freshFeeds });
  });
  await page.goto("/");
  await expect(page.getByTestId("feed-indicator")).toContainText("Feeds fresh");

  // Advance in 15 s steps (the tick interval), letting React render between them.
  for (let i = 0; i < 12; i++) {
    await page.clock.runFor(15_000);
    await page.waitForTimeout(50);
  }
  expect(calls).toBeGreaterThan(1);
  for (const feed of FEEDS) await expect(page.getByTestId(`feed-chip-${feed}`)).toHaveClass(/chip-red/);
  await expect(page.getByTestId("feed-indicator")).toHaveClass(/indicator-red/);
});
