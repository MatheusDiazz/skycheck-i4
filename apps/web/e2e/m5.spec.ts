import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect } from "@playwright/test";

const CORRIDOR_DIR = resolve(import.meta.dirname, "../../../data/corridor");
const readJson = (f: string) => JSON.parse(readFileSync(resolve(CORRIDOR_DIR, f), "utf8"));
const segments = readJson("segments.geojson");
const entryExit = readJson("entry_exit.geojson");

const nowDate = new Date();
const now = nowDate.toISOString();
const plus1 = new Date(nowDate.getTime() + 3600_000).toISOString();
const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((feed) => ({
  feed,
  ok: true,
  last_success_at: now,
  age_s: 120,
  stale: false,
  error: null,
}));

const status = (color: string, p: number | null, hits: unknown[], valid_at: string) => ({
  segment_id: "LAL-TPA",
  color,
  weather_color: color,
  traffic_color: "green",
  borrowed_station: false,
  stations: ["KLAL"],
  missing_stations: [],
  p_below_limits: p,
  valid_at,
  hits,
});

const cycle = {
  cycle_id: "c1",
  generated_at: now,
  valid_at: now,
  source: "replay",
  replay_date: "2026-06-18",
  feeds,
  segments: [{ segment_id: "LAL-TPA", stations: ["KLAL"], borrowed_station: false }],
  stations: [],
  facts: [
    { id: "F-PRED", kind: "prediction", text: "p", values: { probability_pct: 72, lead_min: 60 }, source: "model", observed_at: now, sim: false },
  ],
  hazards: [],
  raw: [],
  statuses: [status("green", 0.05, [], now)],
  horizons: [
    {
      offset_min: 60,
      valid_at: plus1,
      statuses: [
        status(
          "red",
          0.72,
          [
            {
              rule_id: "P_BELOW_GT_60",
              color: "red",
              message: "72% chance of below-limits weather (thunderstorm) at 19:10Z",
              observed: 72,
              threshold: 60,
              threshold_source: "TEAM DEMO SETTING",
              fact_ids: ["F-PRED"],
            },
          ],
          "2026-06-18T18:10:00Z",
        ),
      ],
    },
  ],
};

test("time slider: +1 h redraws colors and detail shows the prediction", async ({ page }) => {
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: segments }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/flights", (r) => r.fulfill({ json: [] }));
  await page.goto("/");

  await expect(page.getByTestId("replay-badge")).toHaveText("REPLAY: weather of 18 Jun 2026");
  await expect(page.getByTestId("adsblol-attribution")).toContainText("adsb.lol");
  await expect(page.getByRole("button", { name: "Segment LAL-TPA: GO" })).toBeVisible();

  await page.getByRole("radio", { name: "+1 h" }).click();
  await expect(page.getByTestId("slider-time")).toContainText(/\+1 h · \d{1,2}:\d{2} (AM|PM) E[SD]T/);
  await expect(page.getByRole("button", { name: "Segment LAL-TPA: NO-GO" })).toBeVisible();

  await page.getByRole("button", { name: "Segment LAL-TPA: NO-GO" }).click();
  const panel = page.getByTestId("segment-detail");
  await expect(panel.getByTestId("prediction")).toHaveText(
    "72% chance of below-limits weather (thunderstorm) at 3:10 PM",
  );
  await expect(panel.getByTestId("segment-at")).toContainText("+1 h");

  // Keyboard: arrow right moves to +2 h, which the response lacks: red NO DATA.
  await page.getByRole("radio", { name: "+1 h" }).focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("button", { name: "Segment LAL-TPA: NO DATA" })).toBeVisible();

  await page.screenshot({ path: "test-results/m5-slider.png" });
});
