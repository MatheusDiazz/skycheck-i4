import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test, expect, type Page } from "@playwright/test";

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

const DEP = "2026-07-01T18:00:00Z";
const mkFlight = (id: string, color: string) => ({
  id,
  sim: true,
  route_id: "ORL-TPA",
  origin: "TPA",
  destination: "ORL",
  departure_at: DEP,
  cruise_mph: 150,
  cruise_alt_ft: 2000,
  timings: [{ segment_id: "LAL-TPA", enter_at: DEP, exit_at: "2026-07-01T18:10:00Z" }],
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
  hits: [],
});
const flights = [
  { flight: mkFlight("SIM-101", "red"), statuses_at_eta: [mkStatus("red")], facts: [] },
  { flight: mkFlight("SIM-103", "green"), statuses_at_eta: [mkStatus("green")], facts: [] },
];

const metar = {
  id: "F-METAR-KLAL-202607011748",
  kind: "metar",
  text: "KLAL visibility 2 mi at 17:48Z",
  values: { visibility_mi: 2 },
  source: "METAR KLAL 011748Z",
  observed_at: "2026-07-01T17:48:00Z",
  raw_ref: "metar:KLAL:1",
  sim: false,
};
const rule = {
  id: "F-RULE-LAL-TPA-VIS",
  kind: "rule",
  text: "Rule VIS_LT_3 fired",
  values: {},
  source: "SkyCheck rules",
  observed_at: "2026-07-01T17:55:00Z",
  sim: false,
};

const briefingView = (id: string, color: string, actions: string[], needsReason = false) => ({
  snapshot_sha256: `sha-${id}-${color}-0123456789abcdef`,
  allowed_actions: actions,
  approve_needs_reason: needsReason,
  snapshot: {
    cycle_id: "c1",
    valid_at: DEP,
    flight: mkFlight(id, color),
    statuses: [mkStatus(color)],
    facts: [metar, rule],
    briefing: {
      flight_id: id,
      generated_at: DEP,
      sentences: [
        { text: "Visibility at KLAL is 2 miles.", fact_ids: [metar.id] },
        { text: "The visibility rule fired for LAL-TPA.", fact_ids: [rule.id, metar.id] },
      ],
      facts: [metar, rule],
      fallback: false,
      fallback_reason: null,
      model: "mock",
      sim: true,
    },
  },
});

const roster = [
  { name: "Dana", role: "dispatcher" },
  { name: "Sam", role: "supervisor" },
];

async function setup(page: Page, opts: { briefing: Record<string, unknown>; onDecision?: (body: Record<string, unknown>) => { status: number; body: unknown } }) {
  const decisions: unknown[] = [];
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: segments }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/flights", (r) => r.fulfill({ json: flights }));
  await page.route("**/api/roster", (r) => r.fulfill({ json: roster }));
  await page.route("**/api/alerts", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/decisions", (r) => r.fulfill({ json: decisions }));
  await page.route("**/api/raw/**", (r) =>
    r.fulfill({ json: { feed: "metar", observed_at: metar.observed_at, payload: "KLAL 011748Z 2SM BR" } }),
  );
  await page.route("**/api/flights/*/briefing", (r) => {
    const id = new URL(r.request().url()).pathname.split("/")[3] ?? "";
    r.fulfill({ json: opts.briefing[id] });
  });
  await page.route("**/api/flights/*/decisions", async (r) => {
    const body = r.request().postDataJSON() as Record<string, unknown>;
    const res = opts.onDecision?.(body) ?? { status: 200, body: {} };
    if (res.status === 200) decisions.unshift(res.body);
    await r.fulfill({ status: res.status, json: res.body });
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/");
}

const cardFor = (page: Page, id: string) => page.getByTestId("flight-card").filter({ hasText: id });

test("briefing with source tags; Hold with a reason lands in the decision log", async ({ page }) => {
  await setup(page, {
    briefing: { "SIM-103": briefingView("SIM-103", "green", ["approve", "hold"]) },
    onDecision: (body) => ({
      status: 200,
      body: {
        id: "d1",
        flight_id: "SIM-103",
        request: body,
        created_at: "2026-07-01T18:01:00Z",
        snapshot: briefingView("SIM-103", "green", []).snapshot,
        snapshot_sha256: "0123456789abcdef0123",
      },
    }),
  });
  await page.getByTestId("user-picker").selectOption("Dana");
  await cardFor(page, "SIM-103").getByRole("button").click();
  await expect(page.getByTestId("briefing")).toHaveCount(0);
  await page.getByTestId("generate-briefing").click();

  await expect(page.getByRole("heading", { name: "Dispatcher decision" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Go · Approve", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "No-go · Hold", exact: true })).toBeEnabled();

  const sentences = page.getByTestId("sentence");
  await expect(sentences).toHaveCount(2);
  await expect(sentences.nth(0)).toContainText("Visibility at KLAL is 2 miles.");
  await expect(sentences.nth(0).getByTestId("fact-tag")).toHaveText("METAR KLAL");
  await expect(sentences.nth(0).getByTestId("sentence-age")).toContainText("12 min old");
  await expect(sentences.nth(1).getByTestId("fact-tag")).toHaveText(["Rule", "METAR KLAL"]);

  await sentences.nth(0).getByTestId("fact-tag").click();
  await expect(page.getByTestId("fact-detail")).toContainText("KLAL visibility 2 mi at 17:48Z");
  await expect(page.getByTestId("raw-payload")).toContainText("KLAL 011748Z 2SM BR");
  await page.getByTestId("briefing").scrollIntoViewIfNeeded();
  await page.screenshot({ path: "test-results/m4.png" });

  await page.getByTestId("btn-hold").click();
  await expect(page.getByTestId("decision-submit")).toBeDisabled();
  await page.getByTestId("hold-code").selectOption("traffic");
  await page.getByTestId("decision-submit").click();
  await expect(page.getByTestId("decision-modal")).toHaveCount(0);

  await page.getByTestId("tab-log").click();
  const row = page.getByTestId("decision-row").first();
  await expect(row).toContainText("SIM-103");
  await expect(row).toContainText("HOLD");
  await expect(row).toContainText("Traffic");
  await expect(row).toContainText("by Dana");
  await expect(row).toContainText("0123456789ab");
});

test("red flight: only Hold and Override; override needs a typed reason and a supervisor", async ({ page }) => {
  let posted: Record<string, unknown> | null = null;
  await setup(page, {
    briefing: { "SIM-101": briefingView("SIM-101", "red", ["hold", "override_approve"]) },
    onDecision: (body) => {
      posted = body;
      return { status: 200, body: { id: "d2", flight_id: "SIM-101", request: body, created_at: DEP, snapshot: briefingView("SIM-101", "red", []).snapshot, snapshot_sha256: "f".repeat(64) } };
    },
  });
  await page.getByTestId("user-picker").selectOption("Dana");
  await cardFor(page, "SIM-101").getByRole("button").click();
  await expect(page.getByTestId("briefing")).toHaveCount(0);
  await page.getByTestId("generate-briefing").click();
  await expect(page.getByTestId("btn-approve")).toHaveCount(0);
  await page.getByTestId("btn-override_approve").click();
  const submit = page.getByTestId("decision-submit");
  await expect(submit).toBeDisabled();
  await page.getByTestId("decision-reason").fill("medical transport, vis improving");
  await expect(submit).toBeDisabled();
  await page.getByTestId("confirmer").selectOption("Sam");
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect(page.getByTestId("decision-modal")).toHaveCount(0);
  expect(posted).toMatchObject({
    action: "override_approve",
    user: "Dana",
    confirmed_by: "Sam",
    confirmed_by_role: "supervisor",
    shown_snapshot_sha256: "sha-SIM-101-red-0123456789abcdef",
  });
});

test("409 color_changed requires another click to generate a briefing", async ({ page }) => {
  await setup(page, {
    briefing: { "SIM-103": briefingView("SIM-103", "green", ["approve", "hold"]) },
    onDecision: () => ({ status: 409, body: { detail: { reason: "color_changed", current: "red" } } }),
  });
  await page.getByTestId("user-picker").selectOption("Dana");
  await cardFor(page, "SIM-103").getByRole("button").click();
  await expect(page.getByTestId("briefing")).toHaveCount(0);
  await page.getByTestId("generate-briefing").click();
  await page.getByTestId("btn-approve").click();
  await page.getByTestId("decision-submit").click();
  await expect(page.getByTestId("decision-notice")).toContainText(
    "Conditions changed. Generate a new briefing before deciding.",
  );
  await expect(page.getByTestId("flight-panel")).toBeVisible();
  await expect(page.getByTestId("sentence")).toHaveCount(0);
  await expect(page.getByTestId("btn-approve")).toHaveCount(0);
  await page.getByTestId("generate-briefing").click();
  await expect(page.getByTestId("sentence")).toHaveCount(2);
});
