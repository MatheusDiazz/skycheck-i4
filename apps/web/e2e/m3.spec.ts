import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect } from "@playwright/test";

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));
const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");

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
  segments: [],
  stations: [],
  facts: [],
  hazards: [],
  raw: [],
  statuses: [],
};

const status = (segment_id: string, color: string, valid_at: string, hits: unknown[] = []) => ({
  segment_id,
  color,
  weather_color: color,
  traffic_color: "green",
  borrowed_station: false,
  stations: [],
  missing_stations: [],
  p_below_limits: 0.1,
  valid_at,
  hits,
});

const timing = (segment_id: string, enter_at: string, exit_at: string) => ({ segment_id, enter_at, exit_at });
const flight = (id: string, departure_at: string, state: string, color: string, timings: unknown[]) => ({
  id,
  sim: true,
  route_id: "ORL-TPA",
  origin: "TPA",
  destination: "ORL",
  departure_at,
  cruise_mph: 150,
  cruise_alt_ft: 2000,
  timings,
  status: color,
  state,
});

const flights = [
  {
    flight: flight("SIM-103", "2026-07-01T20:00:00Z", "scheduled", "green", [
      timing("LAL-TPA", "2026-07-01T20:00:00Z", "2026-07-01T20:10:00Z"),
    ]),
    statuses_at_eta: [status("LAL-TPA", "green", "2026-07-01T20:00:00Z")],
  },
  {
    flight: flight("SIM-101", "2026-07-01T18:00:00Z", "scheduled", "red", [
      timing("LAL-TPA", "2026-07-01T18:00:00Z", "2026-07-01T18:10:00Z"),
      timing("LAL-STX", "2026-07-01T18:10:00Z", "2026-07-01T18:20:00Z"),
    ]),
    statuses_at_eta: [
      status("LAL-TPA", "red", "2026-07-01T18:00:00Z", [
        {
          rule_id: "VIS_LT_3",
          color: "red",
          message: "visibility 2 mi, minimum 3 mi",
          observed: 2,
          threshold: 3,
          threshold_source: "FAA VFR/MVFR – CONFIRM",
          fact_ids: [],
        },
      ]),
      // LAL-STX status deliberately missing: must render red NO DATA
    ],
  },
  {
    flight: flight("SIM-100", "2026-07-01T15:00:00Z", "landed", "green", [
      timing("LAL-TPA", "2026-07-01T15:00:00Z", "2026-07-01T15:10:00Z"),
    ]),
    statuses_at_eta: [status("LAL-TPA", "green", "2026-07-01T15:00:00Z")],
  },
];

test("flight queue: SIM cards in departure order; click opens panel with ETAs", async ({ page }) => {
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: segments }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/flights", (r) => r.fulfill({ json: flights }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");

  const cards = page.getByTestId("flight-card");
  await expect(cards).toHaveCount(3);
  // Departure order, landed last.
  await expect(cards.nth(0)).toContainText("SIM-101");
  await expect(cards.nth(1)).toContainText("SIM-103");
  await expect(cards.nth(2)).toContainText("SIM-100");
  for (let i = 0; i < 3; i++) await expect(cards.nth(i).getByTestId("sim-tag")).toBeVisible();
  await expect(cards.nth(0)).toContainText("TPA → ORL");
  await expect(cards.nth(0)).toContainText("2:00 PM EDT");
  await expect(cards.nth(0).getByTestId("flight-chip")).toContainText("NO-GO");

  await cards.nth(0).getByRole("button").click();
  const panel = page.getByTestId("flight-panel");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("Route status at arrival times");
  const rows = panel.getByTestId("eta-row");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toContainText("LAL-TPA");
  await expect(rows.nth(0)).toContainText("2:00 PM EDT");
  await expect(rows.nth(0)).toContainText("visibility 2 mi, minimum 3 mi");
  await expect(rows.nth(1)).toContainText("NO DATA");

  await page.screenshot({ path: "test-results/m3.png" });
});
