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

  // A map click on a line still selects (wide hit target), and stations follow. Close the open detail
  // first: the corridor is fitted clear of the left rail, so the detail panel may cover ISM-STX.
  await page.getByRole("button", { name: "Close segment details" }).click();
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

  await view.getByRole("button", { name: /Back to Monitor/ }).click();
  await expect(page.getByTestId("monitor")).toBeVisible();
  await expect(page.getByRole("button", { name: /Segment LAL-STX/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("segment-detail")).toBeVisible();
  expect(await camera()).toEqual(before);
});

type Cam = { lng: number; lat: number; zoom: number; bearing: number; pitch: number };
type MapApi = {
  getCenter: () => { lng: number; lat: number };
  getZoom: () => number;
  getBearing: () => number;
  getPitch: () => number;
  project: (l: [number, number]) => { x: number; y: number };
};
const cam = (page: Page) =>
  page.evaluate((): Cam => {
    const m = (window as unknown as { __skycheckMap: MapApi }).__skycheckMap;
    return { lng: m.getCenter().lng, lat: m.getCenter().lat, zoom: m.getZoom(), bearing: m.getBearing(), pitch: m.getPitch() };
  });
/** Pixel position (relative to the map canvas) of a segment's midpoint. */
async function segmentMidpoint(page: Page, id: string) {
  const seg = segments.features.find((f: { properties: { id: string } }) => f.properties.id === id);
  const [a, b] = seg.geometry.coordinates as [number, number][];
  return page.evaluate(
    (ll) => (window as unknown as { __skycheckMap: MapApi }).__skycheckMap.project(ll),
    [(a![0] + b![0]) / 2, (a![1] + b![1]) / 2] as [number, number],
  );
}
const settled = (page: Page) =>
  page.waitForFunction(() => !(window as unknown as { __skycheckMap: { isMoving: () => boolean } }).__skycheckMap.isMoving());

test("a click on a segment selects it; a drag that starts on a segment only pans", async ({ page }) => {
  test.slow();
  await mockBackend(page);
  await page.goto("/");
  const map = page.getByTestId("corridor-map");
  await expect(map).toHaveAttribute("data-ready", "true");
  const canvas = await map.locator("canvas").boundingBox();
  if (!canvas) throw new Error("no canvas");

  // Drag that starts right on ISM-STX: the map pans, nothing is selected.
  const p = await segmentMidpoint(page, "ISM-STX");
  const before = await cam(page);
  await page.mouse.move(canvas.x + p.x, canvas.y + p.y);
  await page.mouse.down();
  await page.mouse.move(canvas.x + p.x + 140, canvas.y + p.y + 70, { steps: 12 });
  await page.mouse.up();
  await settled(page);
  const after = await cam(page);
  expect(Math.abs(after.lng - before.lng) + Math.abs(after.lat - before.lat)).toBeGreaterThan(0.05);
  await expect(page.getByTestId("segment-list").getByRole("button", { pressed: true })).toHaveCount(0);
  await expect(page.getByTestId("segment-detail")).toHaveCount(0);

  // A drag that wanders off and comes back to where it started is still a drag, not a click.
  const q = await segmentMidpoint(page, "ISM-STX");
  await page.mouse.move(canvas.x + q.x, canvas.y + q.y);
  await page.mouse.down();
  await page.mouse.move(canvas.x + q.x + 120, canvas.y + q.y, { steps: 8 });
  await page.mouse.move(canvas.x + q.x, canvas.y + q.y, { steps: 8 });
  await page.mouse.up();
  await settled(page);
  await expect(page.getByTestId("segment-detail")).toHaveCount(0);

  // A plain click on the (moved) segment selects it.
  const r = await segmentMidpoint(page, "ISM-STX");
  await map.locator("canvas").click({ position: { x: r.x, y: r.y } });
  await expect(page.getByRole("button", { name: /Segment ISM-STX/ })).toHaveAttribute("aria-pressed", "true");
});

test("the map stays north-up; Reset map view refits the corridor and keeps selection, layers and time", async ({ page }) => {
  test.slow();
  // Desktop width with room for the corridor between the left rail and the segment detail.
  await page.setViewportSize({ width: 1680, height: 900 });
  await mockBackend(page);
  await page.goto("/");
  const map = page.getByTestId("corridor-map");
  await expect(map).toHaveAttribute("data-ready", "true");
  const box = (await map.locator("canvas").boundingBox())!;
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;

  // Old rotate / pitch gestures: right-drag, ctrl+drag, shift+arrow keys.
  await page.mouse.move(cx, cy);
  await page.mouse.down({ button: "right" });
  await page.mouse.move(cx + 160, cy - 120, { steps: 10 });
  await page.mouse.up({ button: "right" });
  await page.keyboard.down("Control");
  await page.mouse.move(cx, cy);
  await page.mouse.down();
  await page.mouse.move(cx + 160, cy - 120, { steps: 10 });
  await page.mouse.up();
  await page.keyboard.up("Control");
  await map.locator("canvas").focus();
  for (const k of ["Shift+ArrowLeft", "Shift+ArrowRight", "Shift+ArrowUp", "Shift+ArrowDown"]) await page.keyboard.press(k);
  await settled(page);
  let c = await cam(page);
  expect(c.bearing).toBe(0);
  expect(c.pitch).toBe(0);

  // Choose a segment, a layer and a time; then zoom in and pan away.
  await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
  await page.getByRole("checkbox", { name: /T-routes/ }).check();
  await page.getByRole("radio", { name: "+1 h" }).click();
  await page.getByRole("button", { name: "Zoom in" }).click();
  await page.getByRole("button", { name: "Zoom in" }).click();
  await settled(page);
  await page.mouse.move(cx, cy);
  await page.mouse.down();
  await page.mouse.move(cx - 250, cy + 150, { steps: 10 });
  await page.mouse.up();
  // Released over the left rail, MapLibre finishes the drag on the next pointer move.
  await page.mouse.move(cx, cy);
  await settled(page);

  const reset = page.getByRole("button", { name: "Reset map view" });
  await expect(reset).toHaveAttribute("title", /Reset map view/);
  await reset.click();
  await settled(page);
  c = await cam(page);
  expect(c.bearing).toBe(0);
  expect(c.pitch).toBe(0);

  // Every route waypoint is on screen, clear of the left rail and the open segment detail.
  const rail = (await page.getByTestId("map-rail").boundingBox())!;
  const detail = (await page.getByTestId("segment-detail").boundingBox())!;
  for (const w of points) {
    const pt = await page.evaluate(
      (ll) => (window as unknown as { __skycheckMap: MapApi }).__skycheckMap.project(ll),
      w.geometry.coordinates as [number, number],
    );
    const x = box.x + pt.x;
    const y = box.y + pt.y;
    expect(y, w.properties.ident).toBeGreaterThan(box.y);
    expect(y, w.properties.ident).toBeLessThan(box.y + box.height);
    expect(x, w.properties.ident).toBeGreaterThan(rail.x + rail.width);
    expect(x, w.properties.ident).toBeLessThan(detail.x);
  }
  await expect(page.getByRole("button", { name: /Segment LAL-STX/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("checkbox", { name: /T-routes/ })).toBeChecked();
  await expect(page.getByRole("radio", { name: "+1 h" })).toHaveAttribute("aria-checked", "true");
  await expect(page.getByTestId("legend")).toContainText("dotted");
});

test("user picker: one control, works with the keyboard", async ({ page }) => {
  await mockBackend(page);
  await page.route("**/api/roster", (r) =>
    r.fulfill({ json: [{ name: "Dana", role: "dispatcher" }, { name: "Sam", role: "supervisor" }] }),
  );
  await page.goto("/");
  const picker = page.getByTestId("user-picker");
  await expect(picker.locator("option")).toHaveCount(3);
  await picker.focus();
  await expect(picker).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(picker).toHaveValue("Dana");
  await page.keyboard.press("ArrowDown");
  await expect(picker).toHaveValue("Sam");
  await picker.selectOption("Dana");
  await expect(picker).toHaveValue("Dana");
  // The chevron is part of the select's own background: no separate arrow element.
  const appearance = await picker.evaluate((el) => getComputedStyle(el).appearance);
  expect(appearance).toBe("none");
});

/** A long segment detail: LAL-STX with many reasons, so the panel has to scroll. */
async function mockLongDetail(page: Page) {
  const hits = Array.from({ length: 10 }, (_, i) => ({
    rule_id: i % 2 ? "VIS_LT_3" : "NO_DATA",
    color: "red",
    message: `reason ${i + 1}: visibility 2 mi, minimum 3 mi`,
    observed: 2,
    threshold: 3,
    threshold_source: "TEAM DEMO SETTING",
    fact_ids: [],
  }));
  const long = {
    ...cycle,
    statuses: cycle.statuses.map((s) => (s.segment_id === "LAL-STX" ? { ...s, color: "red", hits } : s)),
  };
  await page.route("**/api/corridor", (r) => r.fulfill({ json: long }));
}

const canvasCursor = (page: Page) =>
  page.getByTestId("corridor-map").locator("canvas").evaluate((el) => getComputedStyle(el).cursor);

for (const vp of [
  { name: "desktop", width: 1440, height: 760 },
  { name: "phone", width: 390, height: 844 },
]) {
  test(`segment detail (${vp.name}): close button stays reachable at the bottom, by mouse and keyboard`, async ({ page }) => {
    test.slow();
    await page.setViewportSize({ width: vp.width, height: vp.height });
    await mockBackend(page);
    await mockLongDetail(page);
    await page.goto("/");
    await expect(page.getByTestId("corridor-map")).toHaveAttribute("data-ready", "true");
    const detail = page.getByTestId("segment-detail");
    const close = page.getByRole("button", { name: "Close segment details" });
    const banner = page.getByTestId("prototype-banner");

    const scrollToBottom = async () => {
      if (vp.name === "desktop") {
        const h = await detail.evaluate((el) => (el.scrollTop = el.scrollHeight, el.scrollHeight - el.clientHeight));
        expect(h).toBeGreaterThan(100); // the panel really scrolls
      } else {
        await page.getByTestId("stations").scrollIntoViewIfNeeded();
        await page.mouse.wheel(0, 200);
      }
      await page.waitForTimeout(150);
    };
    const inView = async () => {
      const b = (await close.boundingBox())!;
      const d = (await detail.boundingBox())!;
      if (vp.name === "desktop") {
        // The sticky header sits flush with the panel's top edge: nothing scrolls visibly above it.
        const head = (await detail.locator(".seg-head").boundingBox())!;
        expect(Math.abs(head.y - d.y)).toBeLessThanOrEqual(2);
      }
      const top = vp.name === "desktop" ? d.y : (await banner.boundingBox())!.height;
      expect(b.width).toBeGreaterThanOrEqual(32);
      expect(b.height).toBeGreaterThanOrEqual(32);
      expect(b.y).toBeGreaterThanOrEqual(top - 1);
      expect(b.y + b.height).toBeLessThanOrEqual(vp.height);
      expect(b.x + b.width).toBeLessThanOrEqual(d.x + d.width);
    };

    // Mouse: open, scroll to the bottom, the × is still there; click closes.
    await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
    await expect(detail).toContainText("reason 10");
    await scrollToBottom();
    await inView();
    await close.hover();
    await close.click();
    await expect(detail).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Segment LAL-STX/ })).toHaveAttribute("aria-pressed", "false");

    // Keyboard: reopen, scroll down, focus the × and press Enter.
    await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
    await scrollToBottom();
    // Reach the × by keyboard (Shift+Tab out, Tab back), so it gets the keyboard focus ring.
    await close.focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab");
    await expect(close).toBeFocused();
    await inView();
    const ring = await close.evaluate((el) => getComputedStyle(el).outlineStyle);
    expect(ring).not.toBe("none");
    await page.keyboard.press("Enter");
    await expect(detail).toHaveCount(0);
  });
}

test("left rail and segment detail share one slim scrollbar style", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 700 });
  await mockBackend(page);
  await mockLongDetail(page);
  await page.goto("/");
  await page.getByRole("button", { name: /Segment LAL-STX/ }).click();
  await page.mouse.move(5, 5); // not hovering either panel
  const style = (id: string) =>
    page.getByTestId(id).evaluate((el) => {
      const s = getComputedStyle(el);
      return { w: s.scrollbarWidth, c: s.scrollbarColor, overflow: s.overflowY };
    });
  const rail = await style("map-rail");
  const detail = await style("segment-detail");
  expect(rail.w).toBe("thin");
  expect(rail).toEqual(detail);
  expect(rail.overflow).toBe("auto");
});

test("either mouse button pans without tilting, and grabbing starts only on movement", async ({ page }) => {
  test.slow();
  await page.setViewportSize({ width: 1440, height: 800 });
  await mockBackend(page);
  await page.goto("/");
  const map = page.getByTestId("corridor-map");
  await expect(map).toHaveAttribute("data-ready", "true");
  const box = (await map.locator("canvas").boundingBox())!;
  const x = box.x + box.width * 0.55;
  const y = box.y + box.height * 0.2; // open map, away from the corridor
  await page.mouse.move(x, y);
  expect(await canvasCursor(page)).toBe("grab");

  // Right press alone keeps the camera and cursor in place.
  const before = await cam(page);
  await page.mouse.down({ button: "right" });
  expect(await canvasCursor(page)).toBe("grab");
  expect(await cam(page)).toEqual(before);
  await page.mouse.move(x + 150, y + 90, { steps: 8 });
  expect(await canvasCursor(page)).toBe("grabbing");
  await page.mouse.up({ button: "right" });
  expect(await canvasCursor(page)).toBe("grab");
  const afterRightPan = await cam(page);
  expect(afterRightPan).not.toEqual(before);
  expect(afterRightPan.bearing).toBe(0);
  expect(afterRightPan.pitch).toBe(0);
  await expect(page.getByTestId("segment-detail")).toHaveCount(0);

  // Left press without moving: still a click, not a pan.
  await page.mouse.move(x, y);
  await page.mouse.down();
  expect(await canvasCursor(page)).toBe("grab");
  // Moving with the button down pans: grabbing.
  await page.mouse.move(x + 120, y + 60, { steps: 8 });
  expect(await canvasCursor(page)).toBe("grabbing");
  await page.mouse.up();
  expect(await canvasCursor(page)).toBe("grab");
  expect(await cam(page)).not.toEqual(afterRightPan);
});
