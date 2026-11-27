# AGENTS.md: instructions for AI coding agents on SkyCheck I-4

You are building the **first prototype of SkyCheck I-4** for a **hackathon (4 people, each driving AI agents; work is planned by milestone, not by day)**. SkyCheck is a go/no-go weather briefer and corridor conflict monitor for an air-taxi dispatcher on Florida's I-4 corridor. Read this whole file before you change anything.

**Sources of truth, in order:**
1. This file: the rules and contracts.
2. [`docs/build-plan.md`](docs/build-plan.md): milestones, tasks and acceptance criteria.
3. [`docs/skycheck-spec.txt`](docs/skycheck-spec.txt): the product spec (the PDF is `docs/skycheck-spec.pdf`).
4. [`docs/data-sources.md`](docs/data-sources.md): verified endpoints and terms for each feed.
5. [`docs/fdot-aam-business-plan.pdf`](docs/fdot-aam-business-plan.pdf): the source for routes, aircraft performance and the VFR minimum.

If these disagree, ask a human. Do not guess. Record the answer in `docs/decisions/` (ADR format: `NNNN-title.md`).

**Hackathon requirements (must not change):**
- **All LLM calls use the Google Gemini API.**
- **The solution is hosted on Google Cloud.**

---

## 1. Safety rules (cannot be broken)

These rules **are** the product. Judges test them live. A pull request that breaks one is rejected, even if it is otherwise good.

1. **The LLM never decides a color, a number or an action.** Colors come from `skycheck/core/rules.py`. Timing and distances come from `core/timing.py` and `core/geo.py`. Conflicts come from `core/conflict.py`. The LLM only (a) turns PIREP text into a validated schema and (b) writes sentences from a fact list.
2. **Missing or stale data is red.** Any of these makes the segment **red with reason `NO_DATA`**:
   - **any** station assigned to the segment has a METAR older than **90 min** or is missing;
   - a METAR is missing the visibility or sky-condition fields, or they read `M` (CLR/SKC is not missing);
   - a feed fails;
   - the segment's pipeline throws an exception.

   The traffic feed is treated the same way: if it is down, or older than `TRAFFIC_MAX_AGE` (in `thresholds.py`), traffic is **red `NO_DATA`**. A partial coverage gap is yellow.

   **Green needs a prediction.** If `p_below_limits` is `None` (no model loaded yet, or inference failed), the segment can be at best yellow, with rule `NO_PREDICTION`. A `try/except` must never fall through to green. Unknown means red.
3. **AI can only make things more cautious.** ML predictions and validated PIREPs may raise a segment's severity (green → yellow → red). Nothing an AI produces may lower it. `rules.combine()` takes the max severity.
4. **Every briefing sentence cites fact ids, and every number is checked.** `llm/checker.py` checks that:
   - there are 4–6 sentences;
   - each sentence has at least one fact id that exists;
   - every number in the text matches a `values` entry of a cited fact (after unit normalization and the agreed tolerance);
   - no wording contradicts the code-decided color (e.g. "safe"/"clear to go" on a red segment).

   If any check fails, the UI shows the **plain fact list** instead and logs why. Never retry until the output passes. A single re-ask is allowed; after that, fall back.
5. **PIREP text is untrusted data.** It goes into the prompt only inside clear delimiters, as data. The reader's output must parse into `PirepExtraction`. Anything else is discarded and flagged. The reader sets `injection_suspected` when the text contains instructions. Code also flags it with a heuristic. Injected text must never reach the briefing prompt raw: the briefing sees only facts made from **validated fields**.
6. **The human decides.** No code path approves, holds or reroutes a flight on its own. Approving on yellow needs a typed reason. Approving on red needs a typed reason **plus** a second person with the `supervisor` role, and `confirmed_by != user`. **The API enforces this, not just the UI.** "Suggest alternative" only *proposes* options that pass every check.
7. **Every decision is reproducible.** A decision row stores who, when, the action, the reason and the **full snapshot** (statuses, facts and briefing exactly as shown) plus its SHA-256 hash. **At decision time the API recomputes the flight's color from the latest `CycleResult`.** It rejects the decision with **409** if that color differs from the snapshot's, or if the approval flow does not fit the current color. The UI then refreshes and asks again.
8. **Simulated data is always labeled.** Every air taxi, flight card and generated record carries `sim: true` and shows a `SIM` tag. The prototype banner is on every screen and cannot be dismissed.
9. **Demo settings are labeled.** The traffic alert zone (default 1 mi lateral, ±500 ft vertical) and any threshold not from FAA or FDOT live in `core/thresholds.py` with a `source` field (`"FDOT plan p.26"`, `"FAA VFR/MVFR – CONFIRM"`, `"TEAM DEMO SETTING"`). The UI shows that source.
10. **No secrets in the repo.** Keys come from env vars: `.env` locally (git-ignored) and Secret Manager on GCP. Store no passenger data. Dispatcher names appear only in the decision log.

`core/` is pure, deterministic Python with no network and no LLM calls. It must have at least 90% line coverage plus property tests (Hypothesis) for rule 3.

## 2. Stack and commands

| Area | Tech |
|---|---|
| Front end `apps/web` | React 18, TypeScript (strict), Vite, MapLibre GL, TanStack Query, Zustand, Vitest, Playwright |
| Back end `services/api` | Python 3.12, `uv`, FastAPI, Pydantic v2, SQLAlchemy 2 + Alembic, httpx, APScheduler (local only), pytest, Hypothesis, ruff, mypy |
| Models `models/` | pandas/polars, XGBoost, scikit-learn; artifacts in `models/artifacts/` locally and in GCS in the cloud |
| LLM | **Gemini API** via `google-genai` SDK; models in `GEMINI_MODEL_EXTRACT` / `GEMINI_MODEL_BRIEFING`; structured output with a JSON schema made from Pydantic models |
| Cloud | Cloud Run (api, worker), Firebase Hosting (web), Cloud Scheduler, Cloud SQL Postgres, Cloud Storage, Secret Manager, Artifact Registry, Cloud Build |

```bash
# back end (from services/api)
uv sync
uv run pytest                      # all tests; must pass before any commit
uv run pytest -m "not network"     # offline subset (default in CI)
uv run ruff check . && uv run ruff format --check . && uv run mypy skycheck
uv run uvicorn skycheck.api.main:app --reload
uv run alembic upgrade head        # DATABASE_URL (SQLite default); the app creates missing tables but refuses to start on an out-of-date schema (SchemaOutOfDate) — run this first
SKYCHECK_ROLE=worker uv run python -m skycheck.cycle --once   # one local cycle (replay fixtures) -> data/cache/cycles/latest.json, so the API has data
SKYCHECK_ROLE=worker SKYCHECK_LOCAL_SCHEDULER=1 uv run uvicorn skycheck.api.main:app --port 8001   # worker + a cycle every 5 min

# front end (from apps/web)
pnpm install
pnpm dev
pnpm test && pnpm lint && pnpm typecheck
pnpm gen:api                       # regenerate src/api/types.ts from the API's OpenAPI

# evals (from repo root)
uv run python -m evals.run all     # run from services/api; writes evals/results/*.json → Accuracy tab

# weather model (models lane, from repo root)
uv run --project services/api python -m models.weather.train      # -> models/artifacts/weather-v1*
uv run --project services/api python -m models.weather.evaluate   # -> evals/results/weather.json

# trajectory model #3 (models lane, from repo root)
uv run --project services/api python -m models.trajectory.train      # -> models/artifacts/trajectory-v1*
uv run --project services/api python -m models.trajectory.evaluate   # -> evals/results/traffic_model.json

# demo-day replay pack (data lane, from repo root; see ADR 0003)
uv run --project services/api python scripts/build_demo_day.py build --tracks <tracks.json.gz>
SKYCHECK_REPLAY_DATE=2026-06-18 ...   # replays data/fixtures/demo-day/recordings
# switch the replay day from the UI picker or: curl -X POST :8000/api/replay -H 'content-type: application/json' -d '{"date":"2026-06-18","speed":1}'
# (stored in the cycle store, applied at the worker's next cycle; set WORKER_URL=http://localhost:8001 to apply it at once; ADR 0010)

# staged close-call traffic eval (models lane, from services/api; ADR 0009)
uv run python -m evals.run traffic             # -> evals/results/traffic.json (demo day only)
SKYCHECK_LOCAL_RECORDINGS=<repo>/data/recordings uv run python -m evals.run traffic   # + local recorder days

# history + demo day (models lane)
uv run python ../../scripts/fetch_history.py               # from services/api: IEM METARs + PIREPs → data/raw/iem/
uv run --project services/api python -m models.demo_day.screen [--fixture YYYY-MM-DD]   # from repo root
```

If a command here does not exist yet, creating it is part of your task. Update this section when you create it.

**Pinned on purpose:** TypeScript stays on ~5.9, because `openapi-typescript` crashes on TS 7. `maplibre-gl` 6 has no default export, so use named imports.

## 3. Repository layout and lane ownership

The work is split into **four lanes** that match the team roles. Each lane owns some directories. Work outside your lane only through a contract change (section 4) or a small, clearly described PR.

| Lane | Owns | Subagent |
|---|---|---|
| **frontend** | `apps/web/**` | `frontend-builder` |
| **data** | `services/api/skycheck/ingest/**`, `sim/**`, `store/**`, `data/**`, `scripts/**`, `infra/**` | `data-engineer`, `gcp-infra` |
| **models** | `models/**`, `services/api/skycheck/ml/**`, `evals/weather*`, `evals/traffic*`, Accuracy tab data | `ml-engineer` |
| **llm-safety** | `services/api/skycheck/llm/**`, `evals/pirep*`, `evals/injection*`, `evals/briefing*` | `llm-safety-engineer` |
| *shared* | `services/api/skycheck/core/**`, `contracts.py`, `api/**`, `AGENTS.md`, `docs/**` | any lane; review by `safety-reviewer` required |

```
services/api/skycheck/
  contracts.py       ← shared Pydantic types (section 4). Single source of truth for TS types.
  config.py          ← settings from env (pydantic-settings)
  clock.py           ← Clock protocol: SystemClock | ReplayClock. NEVER call datetime.now() elsewhere.
  core/              ← pure code: freshness, timing, geo, rules, thresholds, conflict, alternatives
  ingest/            ← feeds behind a Source protocol: LiveSource | ReplaySource; recorder
  ml/                ← weather_model.py, trajectory_model.py (load artifact, predict)
  llm/               ← gemini.py (client + MockProvider), pirep_reader.py, briefing.py, checker.py, qa.py
  sim/               ← SIM flight schedule + positions generator (seeded)
  store/             ← SQLAlchemy models, repository functions
  cycle.py           ← the 8-step cycle; pure orchestration of the above
  api/               ← FastAPI routers
```

## 4. Shared contracts

Contracts live in `services/api/skycheck/contracts.py`. The front end consumes **generated** types (`pnpm gen:api` uses openapi-typescript). Never hand-write duplicate types in TS. To change a contract: edit `contracts.py`, regenerate the TS types, fix both sides in the **same PR**, and give the PR a `contract:` prefix.

Starting point (M0 makes it real; refine it, but keep these names):

```python
Color = Literal["green", "yellow", "red"]
FeedName = Literal["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"]

class Fact(BaseModel):          # the ONLY thing the briefing LLM sees
    id: str                     # stable, e.g. "F-METAR-KLAL-202611241853"
    kind: Literal["metar","taf","pirep","cwa","gairmet","prediction","traffic","timing","rule","freshness"]
    text: str                   # code-generated statement: "KLAL visibility 2 mi at 18:53Z"
    values: dict[str, float | str]   # every number the LLM may quote, with unit in key: {"visibility_mi": 2}
    source: str                 # "METAR KLAL 241853Z", "SkyCheck weather model v3", "OpenSky"
    observed_at: datetime       # UTC
    raw_ref: str | None         # GET /api/raw/{raw_ref} returns the original record
    sim: bool = False

class RuleHit(BaseModel):
    rule_id: str                # "VIS_LT_3", "CEIL_1000_3000", "TS_WITHIN_20", "NO_DATA", "NO_PREDICTION", "P_BELOW_GT_30", "P_BELOW_GT_60", "PIREP_MOD_PLUS", "TRAFFIC_IN_ZONE"
    color: Color
    message: str                # "visibility 2 mi, minimum 3 mi"
    observed: float | str | None
    threshold: float | str | None
    threshold_source: str       # from thresholds.py
    fact_ids: list[str]

class SegmentStatus(BaseModel):
    segment_id: str             # "LAL-TPA" (undirected, alphabetical)
    valid_at: datetime          # the time this status describes (slider time or flight ETA)
    color: Color                # = max severity of hits; green only if no hits AND data fresh AND p_below_limits is not None
    weather_color: Color
    traffic_color: Color
    hits: list[RuleHit]
    p_below_limits: float | None   # model #1, 0..1; None → NO_PREDICTION (at best yellow)
    stations: list[str]
    borrowed_station: bool      # SunTrax borrows from KLAL etc.: show the flag

class FlightSegmentTiming(BaseModel):
    segment_id: str; enter_at: datetime; exit_at: datetime

class Flight(BaseModel):
    id: str                     # "SIM-102"
    sim: Literal[True] = True
    route_id: str               # "ORL-TPA"
    departure_at: datetime
    cruise_mph: float           # 120..200 (FDOT plan p.3)
    cruise_alt_ft: int          # 1000..3000
    timings: list[FlightSegmentTiming]
    status: Color               # worst segment color at its ETAs
    state: Literal["scheduled","approved","held","airborne","landed"]

class TrafficTrack(BaseModel):
    icao24: str; callsign: str | None; sim: bool
    positions: list[TrackPoint]           # observed (lat, lon, alt_ft, t)
    predicted: list[PredictedPoint]       # 2–10 min, with an uncertainty radius
    source: str; observed_at: datetime

class Alert(BaseModel):
    id: str; kind: Literal["traffic","weather_change","feed_stale","hold_cleared"]
    flight_id: str | None; segment_id: str | None
    message: str; fact_ids: list[str]; created_at: datetime
    seen_by: str | None; seen_at: datetime | None

class Briefing(BaseModel):
    flight_id: str; generated_at: datetime
    sentences: list[BriefingSentence]     # text + fact_ids
    facts: list[Fact]
    fallback: bool                        # True → UI shows the fact list, not the sentences
    fallback_reason: str | None
    model: str                            # Gemini model id actually used

class PirepExtraction(BaseModel):          # the Gemini response_schema for the PIREP reader
    location_ident: str | None; lat: float | None; lon: float | None
    altitude_ft: int | None
    hazard: Literal["turbulence","icing","wind_shear","thunderstorm","low_visibility","low_ceiling","other","none"]
    severity: Literal["light","moderate","severe","extreme","unknown"]
    injection_suspected: bool
    confidence: float

class Decision(BaseModel):
    id: str; flight_id: str
    action: Literal["approve","hold","override_approve"]
    reason: str | None; hold_reason_code: str | None
    user: str; role: Literal["dispatcher","supervisor"]
    confirmed_by: str | None              # required for override on red; must differ from user (server-enforced)
    confirmed_by_role: Literal["supervisor"] | None
    alternative: AlternativeChoice | None # {departure_at, destination} when the dispatcher picked a suggested option
    created_at: datetime
    snapshot: dict; snapshot_sha256: str
```

**Corridor geometry** (lane `data`, file `data/corridor/`). These are the default waypoints. Refine them from the FDOT plan maps (pp. 9–10, 29–32) and record changes in an ADR.

| Waypoint | Ident | Station(s) |
|---|---|---|
| Tampa Intl | TPA | KTPA |
| Lakeland Linder | LAL | KLAL |
| SunTrax (near Auburndale) | STX | *borrows* KLAL, KGIF, KBOW (flag on screen) |
| Kissimmee Gateway | ISM | KISM |
| Orlando Intl | MCO | KMCO, KORL |
| Melbourne Orlando Intl | MLB | KMLB |
| Space Coast Regional | TIX | KTIX |

| Route | Segments |
|---|---|
| ORL-TPA | ISM-MCO, ISM-STX, LAL-STX, LAL-TPA |
| ORL-SPC | MCO-MLB (with MCO-TIX as an alternate destination) |

Segment ids are **undirected**, with the idents in alphabetical order (`LAL-TPA`, not `TPA-LAL`). Routes list their segments in flight order with a direction flag.
| ORL-STX | ISM-MCO, ISM-STX |
| TPA-STX | LAL-TPA, LAL-STX |

Every vertiport waypoint also has a corridor **entry/exit point** (`entry_exit.geojson`). These points matter most for conflict checks.

**HTTP API** (prefix `/api`; OpenAPI at `/docs`): `GET /corridor?at=` · `GET /flights` · `GET /flights/{id}` · `GET /flights/{id}/briefing` · `POST /flights/{id}/question` · `POST /flights/{id}/decisions` · `POST /flights/{id}/alternatives` · `GET /flights/{id}/report.pdf` · `GET /traffic?at=` · `GET /alerts` · `POST /alerts/{id}/seen` · `GET /raw/{ref}` · `GET /layers/{airspace|troutes|entry_exit|corridor}` · `GET /freshness` · `GET /accuracy` · `POST /replay` · `GET /decisions`.
Internal (worker service only, OIDC): `POST /internal/cycle` · `POST /internal/feeds/{name}/disable|enable` · `POST /internal/stations/{icao}/disable|enable`. Demo step 5 disables **all** Lakeland-area stations (KLAL, KGIF, KBOW), so LAL-TPA, LAL-STX and ISM-STX all turn red.

## 5. Gemini API rules

Verified details are in `docs/data-sources.md#gemini-api`.

- Use **only** `skycheck/llm/gemini.py`. It wraps `google-genai` (never the deprecated `google-generativeai`) and reads `GEMINI_API_KEY`, `GEMINI_MODEL_EXTRACT` (default `gemini-3.5-flash-lite`) and `GEMINI_MODEL_BRIEFING` (default `gemini-4-hydrogen`). Nothing else imports the SDK. Use the **Interactions API** (`client.interactions.create`) first, with `models.generate_content` as a fallback behind the same interface.
- Always request **structured output** (JSON mime type + the Pydantic model's JSON schema) and parse with `Model.model_validate_json`. A parse failure counts as a failure; never "fix up" text with regex.
- Gemini enforces `minItems`/`maxItems` but **silently ignores** `minLength`, `maxLength` and `uniqueItems`. Keep schemas flat and **re-check every constraint in code**.
- **Do not send `temperature`, `top_p` or `top_k`.** Gemini 3.6+ and 4 ignore them, and later versions will reject them. Get determinism from a low thinking level, the schema, the checker, and a **cache keyed by SHA-256(prompt version + fact list)**. That cache makes replayed demo days give the same briefing every time. It is stored in the DB and can be pre-warmed for the demo day.
- Set a timeout and **one** retry. Log the model id, latency and token counts. Never log full prompts that contain user text in production.
- Keep prompts in `skycheck/llm/prompts/*.md`, versioned. Each has a header comment with its purpose and the eval that guards it.
- `LLM_PROVIDER=mock` gives a deterministic `MockProvider` that unit tests and offline demos use. CI never calls the real API. Real-API evals are marked `@pytest.mark.network`.
- Check the model ids against https://aistudio.google.com/docs/models before the demo. Do not hard-code a model from memory.

## 6. Time, replay and determinism

- Every piece of code gets "now" from the injected `Clock`. Replay uses `ReplayClock(start, speed≤10×)` and `ReplaySource` reads from `data/fixtures/` or GCS recordings. **The demo runs in replay mode** on a recorded stormy afternoon.
- The SIM flight generator and the model inference are seeded and deterministic for a given replay date.
- All times are UTC internally. The UI shows local time (America/New_York) **and** the age of the data ("12 min old").

## 7. Definition of done (every task)

- [ ] Tests are written first or alongside the code: unit tests for `core/`, contract tests for the API, Vitest for UI logic, and one Playwright test per user-visible flow in the milestone.
- [ ] `uv run pytest -m "not network"`, ruff, mypy, `pnpm test`, `pnpm lint` and `pnpm typecheck` all pass.
- [ ] No safety rule broken. If you touched `core/`, `llm/`, `contracts.py` or decisions, the **`safety-reviewer`** must review your diff, and you fix what it finds. A lane subagent cannot start other subagents, so it reports "safety review needed" and the orchestrating session runs the review.
- [ ] The acceptance criteria for the milestone in `docs/build-plan.md` are met and ticked there.
- [ ] Docs are updated: this file's commands, `docs/data-sources.md`, and an ADR for any decision.
- [ ] A commit has been made at the checkpoint (section 8).

## 8. Git workflow

- `main` must always run, because it is the demo. Each milestone has one **milestone branch** `m<N>/<slug>` (e.g. `m2/weather-colors`), cut from `main` and pushed to `origin` when the milestone starts. Do the work on lane branches named `<lane>/<milestone>-<slug>`, e.g. `data/m2-metar-ingest`, cut from the **milestone branch** (`git checkout -b data/m2-metar-ingest origin/m2/weather-colors`). Use one **git worktree** per lane or agent, so that parallel agents never share a working tree.
- **Commit at every checkpoint:** a test passing, a sub-feature working, or before a risky refactor. Keep commits small. Use Conventional Commits: `feat(core): add NO_DATA freshness rule`. Prefixes: `feat`, `fix`, `test`, `refactor`, `docs`, `chore`, `contract`, `infra`, `eval`.
- **Lane PRs go into the milestone branch, never into `main`.** Push the lane branch under the same name (`git push -u origin data/m2-metar-ingest`) and run `gh pr create --base m2/weather-colors`. Merge it with a merge commit so each lane's history stays visible. Pull the milestone branch into your lane branch before you open the PR if it has moved.
- **One PR per milestone goes into `main`:** milestone branch → `main`, opened when every lane slice is merged, all checks pass and `safety-reviewer` has passed `git diff main...m<N>/<slug>`. It lists the criteria met and the evidence. Squash-merge. Only the repo owner merges to `main`. CI (Cloud Build or GitHub Actions) runs the offline tests on every PR.
- **Working ahead** (build plan, marked *ahead*): branch from the current milestone branch and keep the branch until that later milestone's branch exists. Then rebase or merge it onto that branch and PR into it.
- Never commit `.env`, keys, service-account JSON or large raw data. Raw data goes to GCS, and `scripts/fetch_history.py` downloads it.
- Never force-push `main`. Never rewrite another lane's history.

## 9. How agents should work here

- **Start each task** by reading the milestone in `docs/build-plan.md`. State which acceptance criteria you are targeting, then plan.
- **Use the lane subagents** in `.claude/agents/` (Claude Code) for focused work in their area. Use **`safety-reviewer`** before merging anything that touches the safety path. Use read-only exploration subagents for wide searches, so your own context stays small.
- **Parallelize across lanes, not within a file.** Two agents must not edit the same file at the same time. Contracts first, then fan out.
- **Ask a human** when the spec is unclear, when a public data source's terms or access are unclear, or before anything that costs money or is public (a GCP resource, a deploy, a GitHub visibility change). Do not invent FAA rules. Mark uncertain thresholds `CONFIRM`.
- **Do not** add features outside the spec. Do not add auth beyond the simple name + role picker the demo needs. Do not swap the stack. Do not make any LLM other than Gemini.
- When you finish, report what you did, what you verified (with command output) and what is left.

## 10. Google Cloud conventions

Verified details are in `docs/data-sources.md#google-cloud-hosting`.

- Project and region come from `GCP_PROJECT` / `GCP_REGION` (default `us-east1`).
- **One back-end image, two Cloud Run services:**
  - `skycheck-api`: public, serves `/api/*`.
  - `skycheck-worker`: private (`--no-allow-unauthenticated`), serves `/internal/*`, `--timeout=300`.

  The `SKYCHECK_ROLE=api|worker` env var picks which routers are mounted.
- **Front end:** Firebase Hosting serves `apps/web/dist` and rewrites `/api/**` to `skycheck-api`. That gives one origin and no CORS.
- **Cloud Run is stateless and throttles CPU outside requests.** Keep **no** state on local disk and run no background threads. Cloud Scheduler `skycheck-cycle` (`*/5 * * * *`, OIDC with audience = worker URL) calls `POST /internal/cycle`, and the cycle runs **inside that request**. It writes a `CycleResult` (statuses, facts, alerts, freshness) to the DB, and the API serves the latest one. APScheduler is for local dev only.
- **DB:** Cloud SQL Postgres `skycheck-pg` (smallest tier) through `cloud-sql-python-connector` with `refresh_strategy="LAZY"`. SQLite locally, on the same SQLAlchemy models.
- **Bucket:** `gs://${GCP_PROJECT}-skycheck/{raw,recordings,models,evals}`.
- **Secrets:** Secret Manager mounted as env vars with **pinned versions** (`GEMINI_API_KEY=gemini-api-key:1`). They are `GEMINI_API_KEY`, `OPENSKY_CLIENT_ID`, `OPENSKY_CLIENT_SECRET`, `ADSBLOL_API_KEY` and `DATABASE_URL`.
- **Deploy:** `gcloud run deploy --source services/api` with our own Dockerfile. CI/CD uses a Cloud Build trigger on `main`.
- **Infrastructure as scripts:** every GCP resource is created by a script in `infra/` (no unscripted console clicking). A human approves the first run of anything that creates resources or costs money.

## 11. External feed etiquette (keeps us from being blocked)

- Only the **worker** calls external feeds, once per cycle, and caches the results. Browsers never call them.
- aviationweather.gov: custom User-Agent, at most 100 requests/min, at most 30 days of history.
- OpenSky: OAuth2 client credentials, about 4,000 credits/day.
- IEM: 1 request/s; pull history once and store it in GCS.
- FAA ADDS: never call it live. Use the committed GeoJSON.
- Show attribution in the UI footer: OpenSky Network, and "© adsb.lol contributors, ODbL" when adsb.lol is used.
