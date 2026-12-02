import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect, type Page } from "@playwright/test";

/** Map readability + Feed health, on mocked backend answers built from the committed corridor data. */

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));
const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");
type Waypoint = { ident: string; name: string; lat: number; lon: number; approx: boolean; stations: string[] };
const points = (readJson("waypoints.json").waypoints as Waypoint[]).map((w) => ({
  type: "Feature",
  properties: { ident: w.ident, name: w.name, approx: w.approx, stations: w.stations },
  geometry: { type: "Point", coordinates: [w.lon, w.lat] },
}));
const corridorLayer = { type: "FeatureCollection", features: [...segments.features, ...points] };
const assigned: Record<string, { stations: string[]; borrowed: boolean }> = readJson("stations.json").segments;
const ids: string[] = segments.features.map((f: { properties: { id: string } }) => f.properties.id);

const now = new Date().toISOString();
const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((feed) => ({
  feed,
  ok: feed !== "traffic",
  last_success_at: now,
  age_s: 120,
  stale: feed === "traffic",
  error: feed === "traffic" ? "traffic: recording gap" : null,
}));
const cycle = {
  cycle_id: "c1",
  generated_at: now,
  valid_at: now,
  source: "replay",
  feeds,
  segments: ids.map((id) => ({ segment_id: id, stations: assigned[id]?.stations ?? [], borrowed_station: !!assigned[id]?.borrowed })),
  stations: [],
  facts: [],
  hazards: [],
  raw: [],
  statuses: ids.map((id) => ({
    segment_id: id,
    color: "yellow",
    weather_color: "yellow",
    traffic_color: "green",
    borrowed_station: !!assigned[id]?.borrowed,
    stations: assigned[id]?.stations ?? [],
    missing_stations: [],
    p_below_limits: null,
    valid_at: now,
    hits: [],
  })),
};

async function mockBackend(page: Page) {
  await page.route("https://tiles.openfreemap.org/**", (r) => r.fulfill({ json: { version: 8, sources: {}, layers: [] } }));
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: corridorLayer }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/replay", (r) =>
    r.fulfill({ json: { mode: "live", date: null, now, speed: 1, available_dates: [] } }),
  );
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
}

type M = {
  querySourceFeatures: (s: string) => { properties: Record<string, unknown> }[];
  getCenter: () => { lng: number; lat: number };
  getZoom: () => number;
};

test("route nodes come from segment ends; supporting stations appear only for the selected segment", async ({ page }) => {
  await mockBackend(page);
  await page.goto("/");
  const map = page.getByTestId("corridor-map");
  await expect(map).toHaveAttribute("data-ready", "true");
  const nodes = () =>
    page.evaluate(() =>
      [...new Set((window as unknown as { __skycheckMap: M }).__skycheckMap.querySourceFeatures("route_nodes").map((f) => f.properties.ident))].sort(),
    );
  await expect.poll(nodes).toEqual(["ISM", "LAL", "MCO", "MLB", "STX", "TIX", "TPA"]);
  await expect(map).toHaveAttribute("data-stations", "");

  await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
  await expect(map).toHaveAttribute("data-stations", "KGIF KBOW");
  await page.getByRole("button", { name: /Segment MCO-MLB/ }).click();
  await expect(map).toHaveAttribute("data-stations", "KORL");
  await page.getByRole("button", { name: /Segment LAL-TPA/ }).click();
  await expect(map).toHaveAttribute("data-stations", "");

  // A map click on a line still selects (wide hit target), and stations follow.
  const seg = segments.features.find((f: { properties: { id: string } }) => f.properties.id === "ISM-STX");
  const [a, b] = seg.geometry.coordinates as [number, number][];
  const pt = await page.evaluate(
    (ll) => (window as unknown as { __skycheckMap: { project: (l: [number, number]) => { x: number; y: number } } }).__skycheckMap.project(ll),
    [(a![0] + b![0]) / 2, (a![1] + b![1]) / 2] as [number, number],
  );
  await map.locator("canvas").click({ position: { x: pt.x, y: pt.y } });
  await expect(page.getByRole("button", { name: /Segment ISM-STX/ })).toHaveAttribute("aria-pressed", "true");
  await expect(map).toHaveAttribute("data-stations", "KGIF KBOW");
  await expect(page.getByTestId("legend")).toContainText("Supporting weather station");
  await expect(page.getByTestId("legend")).toContainText("borrows KLAL/KGIF/KBOW");
});

test("Feed health tab and back: selection and map position are kept", async ({ page }) => {
  await mockBackend(page);
  await page.goto("/");
  await expect(page.getByTestId("corridor-map")).toHaveAttribute("data-ready", "true");
  await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
  await page.waitForTimeout(500);
  const camera = () =>
    page.evaluate(() => {
      const m = (window as unknown as { __skycheckMap: M }).__skycheckMap;
      return { c: m.getCenter().lng.toFixed(5) + "," + m.getCenter().lat.toFixed(5), z: m.getZoom().toFixed(3) };
    });
  const before = await camera();

  await page.getByTestId("tab-feeds").click();
  const view = page.getByTestId("feed-health");
  await expect(view.getByRole("heading", { name: "Feed health" })).toBeFocused();
  await expect(view).toContainText("1 of 7 feeds need attention");
  await expect(view.getByTestId("feed-row-traffic")).toContainText("Stale");
  await expect(view.getByTestId("feed-row-traffic")).toContainText("traffic: recording gap");
  await expect(view.getByTestId("feed-row-metar")).toContainText("Fresh");
  await expect(page.getByTestId("monitor")).toBeHidden();

  await view.getByRole("button", { name: /Back to monitor/ }).click();
  await expect(page.getByTestId("monitor")).toBeVisible();
  await expect(page.getByRole("button", { name: /Segment LAL-STX/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("segment-detail")).toBeVisible();
  expect(await camera()).toEqual(before);
});
