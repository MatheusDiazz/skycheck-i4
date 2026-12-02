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
const briefingView = {
  snapshot_sha256: "sha-yellow-0123456789abcdef",
  allowed_actions: ["approve", "hold"],
  approve_needs_reason: true,
  snapshot: {
    cycle_id: "c1",
    valid_at: DEP,
    flight: mkFlight("SIM-102", "yellow"),
    statuses: [mkStatus("yellow")],
    facts: [metar],
    briefing: {
      flight_id: "SIM-102",
      generated_at: DEP,
      sentences: [{ text: "Visibility at KLAL is 2 miles.", fact_ids: [metar.id] }],
      facts: [metar],
      fallback: false,
      fallback_reason: null,
      model: "mock",
      sim: true,
    },
  },
};

const ALT = { departure_at: "2026-07-01T18:30:00Z", destination: "ORL" };
const accuracy = {
  evals: [
    {
      id: "weather",
      title: "Weather model",
      file: "weather.json",
      generated_at: null,
      model: "weather-v1",
      provider: null,
      set_size: 1234,
      targets_met: false,
      test_period: "2026-06-01 to 2026-10-31",
      notes: ["model alone does not meet the ship rule; the product uses max(model, observation rules)", "Evaluation uses a chronological test split."],
      metrics: [
        { name: "missed_danger_rate", label: "Missed danger (said OK, was below limits)", unit: "ratio", better: "lower", value: 0.123, target: 0.05, baseline: 0.2, baseline_label: "persistence", met: false },
        { name: "auc", label: "AUC", unit: "ratio", better: "higher", value: 0.9, target: 0.8, baseline: null, baseline_label: null, met: true },
        { name: "holdouts", label: "Holdout groups", unit: "count", better: "higher", value: 3, target: null, baseline: null, baseline_label: null, met: null },
      ],
    },
    {
      id: "traffic", title: "Staged traffic alerts", file: "traffic.json",
      generated_at: null, model: null, provider: null, set_size: 8,
      targets_met: true, test_period: "June replay", metrics: [], notes: [],
    },
  ],
};

async function setup(page: Page, opts: { answer?: unknown; red?: boolean } = {}) {
  const replay = { available_dates: ["2026-06-18"], date: null as string | null, mode: "live", now, speed: 1 };
  const posted: Record<string, unknown> = {};
  await page.route("https://tiles.openfreemap.org/**", (r) =>
    r.fulfill({ json: { version: 8, sources: {}, layers: [] } }),
  );
  await page.route("**/api/layers/corridor", (r) => r.fulfill({ json: segments }));
  await page.route("**/api/layers/entry_exit", (r) => r.fulfill({ json: entryExit }));
  await page.route("**/api/freshness", (r) => r.fulfill({ json: feeds }));
  await page.route("**/api/corridor", (r) => r.fulfill({ json: cycle }));
  await page.route("**/api/flights", (r) =>
    r.fulfill({ json: [{ flight: mkFlight("SIM-102", "yellow"), statuses_at_eta: [mkStatus("yellow")], facts: [] }] }),
  );
  await page.route("**/api/roster", (r) => r.fulfill({ json: [{ name: "Dana", role: "dispatcher" }] }));
  await page.route("**/api/alerts", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/decisions", (r) => r.fulfill({ json: [] }));
  await page.route("**/api/raw/**", (r) =>
    r.fulfill({ json: { feed: "metar", observed_at: metar.observed_at, payload: "KLAL 011748Z 2SM BR" } }),
  );
  await page.route("**/api/flights/*/briefing", (r) =>
    r.fulfill({
      json: opts.red
        ? { ...briefingView, allowed_actions: ["hold", "override_approve"], approve_needs_reason: false }
        : briefingView,
    }),
  );
  await page.route("**/api/accuracy", (r) => r.fulfill({ json: accuracy }));
  await page.route("**/api/replay", async (r) => {
    if (r.request().method() === "POST") {
      const body = r.request().postDataJSON() as { date: string | null; speed: number };
      posted.replay = body;
      replay.mode = body.date ? "replay" : "live";
      replay.date = body.date;
      replay.speed = body.speed;
      replay.now = "2026-06-18T18:00:00Z";
    }
    await r.fulfill({ json: replay });
  });
  await page.route("**/api/flights/*/alternatives", (r) =>
    r.fulfill({
      json: {
        flight_id: "SIM-102",
        note: null,
        searched: 6,
        options: [
          { ...ALT, fact_ids: [], route_id: "ORL-TPA", shift_min: 30, status: "green", summary: "depart 14:30 (+30 min): all segments green", timings: [] },
        ],
      },
    }),
  );
  await page.route("**/api/flights/*/question", (r) => {
    posted.question = r.request().postDataJSON();
    return r.fulfill({ json: opts.answer });
  });
  await page.route("**/api/flights/*/decisions", async (r) => {
    posted.decision = r.request().postDataJSON();
    await r.fulfill({
      json: {
        id: "d9",
        flight_id: "SIM-102",
        request: posted.decision,
        created_at: DEP,
        snapshot: briefingView.snapshot,
        snapshot_sha256: "f".repeat(64),
      },
    });
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/");
  return posted;
}

const answerBase = {
  facts: [metar],
  fallback: false,
  fallback_reason: null,
  flight_id: "SIM-102",
  generated_at: DEP,
  model: "mock",
  question: "Why yellow?",
  sentences: [{ text: "Visibility is 2 miles.", fact_ids: [metar.id] }],
  what_if: {
    color: "green",
    departure_at: ALT.departure_at,
    destination: "ORL",
    fact_ids: [],
    segment_colors: { "LAL-TPA": "green" },
  },
};

test("pick a replay date shows the non-dismissable badge", async ({ page }) => {
  const posted = await setup(page);
  await expect(page.getByTestId("replay-mode-badge")).toHaveCount(0);
  await page.getByTestId("replay-date").selectOption("2026-06-18");
  await page.getByTestId("replay-speed").fill("50");
  await page.getByTestId("replay-start").click();
  await expect(page.getByTestId("replay-mode-badge")).toHaveText("REPLAY 2026-06-18 · 10×");
  await expect(page.getByTestId("replay-mode-badge").getByRole("button")).toHaveCount(0);
  await expect(page.getByTestId("replay-clock")).toContainText("Z");
  expect(posted.replay).toMatchObject({ date: "2026-06-18", speed: 10 });
  await page.screenshot({ path: "test-results/m9-replay.png" });
});

test("accuracy tab lists missed danger first with set size and notes", async ({ page }) => {
  await setup(page);
  await page.getByTestId("tab-accuracy").click();
  const card = page.getByTestId("eval-card").first();
  await expect(card.getByTestId("eval-meta")).toContainText("Set size: 1234");
  await expect(card.getByTestId("eval-meta")).toContainText("2026-06-01 to 2026-10-31");
  const rows = card.getByTestId("metric-row");
  await expect(rows.first()).toContainText("Missed danger");
  await expect(rows.first()).toContainText("12.3%");
  await expect(rows.first()).toContainText("≤ 5%");
  await expect(rows.first()).toContainText("persistence");
  await expect(rows.first()).toContainText("✗ not met");
  await expect(rows.nth(1)).toContainText("✓ met");
  await expect(card.getByTestId("eval-note")).toContainText("max(model, observation rules)");
  const extra = card.getByText("Holdout groups");
  await expect(extra).toBeHidden();
  await card.getByText("More metrics").click();
  await expect(extra).toBeVisible();
  await card.getByText("Method and limitations").click();
  await expect(card.getByText("Evaluation uses a chronological test split.")).toBeVisible();
  const traffic = page.getByRole("button", { name: "Conflict alerts" });
  await traffic.click();
  await expect(traffic).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("eval-card")).toHaveCount(1);
  await expect(page.getByRole("heading", { name: "Staged traffic alerts" })).toBeVisible();
  await page.getByRole("button", { name: "Weather forecasts" }).click();
  await expect(extra).toBeHidden();
  await page.screenshot({ path: "test-results/m9-accuracy.png" });
});

test("suggest alternative, choose it, the decision request carries it", async ({ page }) => {
  const posted = await setup(page);
  await page.getByTestId("user-picker").selectOption("Dana");
  await page.getByTestId("flight-card").filter({ hasText: "SIM-102" }).getByRole("button").click();
  await page.getByTestId("generate-briefing").click();
  await page.getByTestId("btn-alternatives").click();
  const opt = page.getByTestId("alt-option");
  await expect(opt).toContainText("all segments green");
  await expect(opt).toContainText("ORL");
  await opt.getByTestId("alt-choose").click();
  await expect(page.getByTestId("chosen-alternative")).toBeVisible();
  expect(posted.decision).toBeUndefined();
  await page.getByTestId("btn-approve-alternative").click();
  await page.getByTestId("decision-reason").fill("alternative window is clear");
  await page.getByTestId("decision-submit").click();
  await expect(page.getByTestId("decision-modal")).toHaveCount(0);
  expect(posted.decision).toMatchObject({ action: "approve", alternative: ALT });
  await expect(page.getByTestId("report-link-new")).toHaveAttribute("href", /report\.pdf\?decision_id=d9/);
});

test("ask a question: sentences with chips and what-if", async ({ page }) => {
  const posted = await setup(page, { answer: answerBase });
  await page.getByTestId("flight-card").filter({ hasText: "SIM-102" }).getByRole("button").click();
  await expect(page.getByTestId("question-box")).toContainText("Answers use only current facts");
  await page.locator("summary").getByText("Ask a question", { exact: true }).click();
  await page.getByTestId("question-input").fill("Why yellow?");
  await page.getByTestId("question-submit").click();
  const ans = page.getByTestId("answer");
  await expect(ans.getByTestId("sentence")).toContainText("Visibility is 2 miles.");
  await expect(ans.getByTestId("fact-tag")).toHaveText("METAR KLAL");
  await expect(ans.getByTestId("what-if")).toContainText("LAL-TPA");
  expect(posted.question).toEqual({ question: "Why yellow?" });
});

test("ask a question: fallback shows facts and the reason, not sentences", async ({ page }) => {
  await setup(page, {
    answer: { ...answerBase, fallback: true, fallback_reason: "number mismatch", what_if: null },
  });
  await page.getByTestId("flight-card").filter({ hasText: "SIM-102" }).getByRole("button").click();
  await page.locator("summary").getByText("Ask a question", { exact: true }).click();
  await page.getByTestId("question-input").fill("Why yellow?");
  await page.getByTestId("question-submit").click();
  await expect(page.getByTestId("answer-fallback")).toContainText("answer could not be verified: number mismatch");
  await expect(page.getByTestId("answer").getByTestId("fact-list")).toContainText("KLAL visibility 2 mi");
  await expect(page.getByTestId("answer").getByText("Visibility is 2 miles.")).toHaveCount(0);
});

test("red flight: Approve alternative sends the alternative; Hold after choosing sends none", async ({ page }) => {
  const posted = await setup(page, { red: true });
  await page.getByTestId("user-picker").selectOption("Dana");
  await page.getByTestId("flight-card").filter({ hasText: "SIM-102" }).getByRole("button").click();
  await page.getByTestId("generate-briefing").click();
  await page.getByTestId("btn-alternatives").click();
  await expect(page.getByTestId("alt-option")).toContainText("SIM");
  await page.getByTestId("alt-choose").click();
  await expect(page.getByTestId("btn-approve")).toHaveCount(0);

  // Hold still works and carries no alternative.
  await page.getByTestId("btn-hold").click();
  await page.getByTestId("hold-code").selectOption("traffic");
  await page.getByTestId("decision-submit").click();
  await expect(page.getByTestId("decision-modal")).toHaveCount(0);
  expect((posted.decision as Record<string, unknown>).alternative).toBeNull();
  expect((posted.decision as Record<string, unknown>).action).toBe("hold");

  // A recorded decision clears the option and the briefing snapshot.
  await expect(page.getByTestId("btn-approve-alternative")).toHaveCount(0);
  await page.getByTestId("generate-briefing").click();
  await page.getByTestId("alt-choose").click();
  await page.getByTestId("btn-approve-alternative").click();
  await page.getByTestId("decision-submit").click();
  await expect(page.getByTestId("decision-modal")).toHaveCount(0);
  expect(posted.decision).toMatchObject({ action: "approve", alternative: ALT });
});

test("ask a question: a what-if that was not computed is always shown as a notice", async ({ page }) => {
  const notComputed = {
    id: "F-Q-SIM-102-WHATIF-NOT-COMPUTED",
    kind: "rule",
    text: "What-if not computed: the requested time is outside the forecast horizon.",
    values: {},
    source: "SkyCheck rules",
    observed_at: DEP,
    sim: false,
  };
  await setup(page, { answer: { ...answerBase, facts: [metar, notComputed], what_if: null } });
  await page.getByTestId("flight-card").filter({ hasText: "SIM-102" }).getByRole("button").click();
  await page.locator("summary").getByText("Ask a question", { exact: true }).click();
  await page.getByTestId("question-input").fill("What if I leave at midnight?");
  await page.getByTestId("question-submit").click();
  const notice = page.getByTestId("answer").getByTestId("whatif-not-computed");
  await expect(notice).toContainText("What-if not computed");
  // no sentence cites it, and the notice is still there
  await expect(page.getByTestId("answer").getByTestId("sentence")).toHaveCount(1);
});
