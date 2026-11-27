import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect } from "@playwright/test";

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));
const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");
const corridorLayer = { type: "FeatureCollection", features: segments.features };

const now = new Date().toISOString();
const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((feed) => ({
  feed,
  ok: true,
  last_success_at: now,
  age_s: 120,
  stale: false,
  error: null,
}));

const cycle = {
  cycle_id: "c1",
  generated_at: now,
  valid_at: now,
  source: "replay",
  feeds,
  segments: [{ segment_id: "LAL-STX", stations: ["KLAL", "KGIF", "KBOW"], borrowed_station: true }],
  stations: [
    { icao: "KLAL", missing: false, age_s: 600, observed_at: now, visibility_mi: 2, ceiling_ft: 900, present_weather: ["BR"], sky_reported: true },
    { icao: "KGIF", missing: true, sky_reported: false },
    { icao: "KBOW", missing: true, sky_reported: false },
  ],
  facts: [
    { id: "F-METAR-KLAL", kind: "metar", text: "KLAL visibility 2 mi", values: { visibility_mi: 2 }, source: "METAR KLAL", observed_at: now, raw_ref: "metar-klal", sim: false },
  ],
  hazards: [],
  raw: [],
  statuses: [
    {
      segment_id: "LAL-STX",
      color: "red",
      weather_color: "red",
      traffic_color: "green",
      borrowed_station: true,
      stations: ["KLAL", "KGIF", "KBOW"],
      missing_stations: ["KGIF", "KBOW"],
      p_below_limits: null,
      valid_at: now,
      hits: [
        {
          rule_id: "VIS_LT_3",
          color: "red",
          message: "visibility 2 mi, minimum 3 mi",
          observed: 2,
          threshold: 3,
          threshold_source: "FAA VFR/MVFR – CONFIRM",
          fact_ids: ["F-METAR-KLAL"],
        },
      ],
    },
  ],
};

test("click a segment: detail panel shows rules, stations, borrowed flag and raw report", async ({ page }) => {
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: corridorLayer }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/raw/metar-klal", (r) =>
    r.fulfill({
      json: { ref: "metar-klal", feed: "metar", observed_at: now, payload: "KLAL 011700Z 00000KT 2SM BR OVC009", sim: false },
    }),
  );
  await page.goto("/");

  // A segment with no status is red NO DATA, never green.
  await expect(page.getByRole("button", { name: "Segment ISM-MCO: NO DATA" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Segment LAL-STX: NO-GO" })).toBeVisible();

  await page.getByRole("button", { name: "Segment LAL-STX: NO-GO" }).click();
  const panel = page.getByTestId("segment-detail");
  await expect(panel).toBeVisible();
  await expect(panel.getByTestId("segment-chip")).toContainText("NO-GO");
  await expect(panel.getByTestId("hits")).toContainText("visibility 2 mi, minimum 3 mi");
  await expect(panel.getByTestId("hits")).toContainText("FAA VFR/MVFR – CONFIRM");
  await expect(panel.getByTestId("hits")).toContainText("unconfirmed");
  await expect(panel.getByTestId("borrowed-flag")).toContainText("Borrows KLAL, KGIF, KBOW");
  await expect(panel.getByTestId("no-forecast")).toContainText("No forecast model yet");
  await expect(panel.getByTestId("stations")).toContainText("KGIF ▲ missing");

  await panel.getByRole("button", { name: /raw metar-klal/ }).click();
  await expect(panel.getByTestId("raw-payload")).toContainText("KLAL 011700Z");

  await page.screenshot({ path: "test-results/m2-segment-detail.png" });

  await page.getByRole("button", { name: "Segment ISM-MCO: NO DATA" }).click();
  await expect(page.getByTestId("segment-detail").getByTestId("segment-chip")).toContainText("NO DATA");
});
