# What the skeleton does (state at the start of M2)

M0 (Foundations) and M1 (Skeleton) are closed. This page explains what exists, how the parts connect, and what each file does, so that every lane can start M2 from the same picture.

**In one paragraph:** the worker collects every feed (METAR, TAF, PIREP, CWA, G-AIRMET, traffic, airspace), live or from a recording. Every 5 minutes it writes one `CycleResult` that holds the feed health, the latest observation per station and the segment list. The public API serves only that stored result. The web app shows a map of the corridor and a red/green age chip per feed. **No colors are computed yet:** `statuses=[]` everywhere, and the map's segments are gray. Computing the colors is M2.

---

## 1. Flow

```mermaid
flowchart TD
    subgraph Feeds["External feeds (only the worker or recorder calls them)"]
        AWC["aviationweather.gov<br/>METAR, TAF, PIREP, CWA, G-AIRMET"]
        OSK["OpenSky<br/>traffic states"]
        ADDS["FAA ADDS airspace<br/>(downloaded once, committed)"]
    end

    REC["ingest/recorder.py<br/>weather every 5 min, traffic every 60 s"]
    RECS[("Recordings<br/>YYYY-MM-DD/feed/HHMMSSZ.json.gz<br/>data/fixtures/recordings or GCS")]

    AWC --> REC
    OSK --> REC
    REC --> RECS

    subgraph Worker["Worker (SKYCHECK_ROLE=worker, private)"]
        SCHED["Cloud Scheduler skycheck-cycle<br/>every 5 min, OIDC<br/>(APScheduler locally)"]
        LIVE["LiveSource"]
        REPLAY["ReplaySource"]
        PARSE["parse.parse_raw<br/>one parser for live and replay"]
        CYCLE["cycle.run_cycle<br/>FeedStatus per feed<br/>StationObs per station<br/>statuses = [] until M2"]
        SW["Outage switches<br/>/internal/feeds or stations/.../disable"]
    end

    AWC --> LIVE
    OSK --> LIVE
    RECS --> REPLAY
    SCHED -->|POST /internal/cycle| CYCLE
    LIVE --> PARSE
    REPLAY --> PARSE
    PARSE -->|FeedResult| CYCLE
    SW -.->|disabled feed or station = failure| LIVE
    SW -.-> REPLAY

    STORE[("CycleStore<br/>cycles/latest.json + switches.json<br/>local file or GCS")]
    CYCLE -->|CycleResult| STORE

    subgraph API["API (SKYCHECK_ROLE=api, public, read-only)"]
        CORR["GET /api/corridor"]
        FRESH["GET /api/freshness<br/>re-ages with wall clock"]
        LAYERS["GET /api/layers/{name}"]
    end

    STORE --> CORR
    STORE --> FRESH
    CORRIDOR[("data/corridor/*.geojson<br/>waypoints, segments, routes,<br/>entry/exit, stations, airspace")]
    ADDS --> CORRIDOR
    CORRIDOR --> LAYERS

    subgraph Web["Web app (apps/web, Firebase Hosting)"]
        BANNER["PrototypeBanner<br/>cannot be dismissed"]
        TOP["TopBar<br/>one age chip per feed"]
        MAP["CorridorMap<br/>gray segments, airports,<br/>entry/exit points"]
    end

    FRESH --> TOP
    LAYERS --> MAP
    CORR -. "not used by the UI yet (M2)" .-> MAP
```

In the cloud, Firebase Hosting serves the web app and rewrites `/api/**` to the `skycheck-api` Cloud Run service, so the browser sees one origin. Locally, Vite proxies `/api` to `uvicorn`.

### The main ideas behind the flow

- **Failures are never silent.** A feed that fails, raises an exception, is disabled or returns an empty answer becomes `ok=False` with an error. Every station it feeds becomes `missing`. Nothing ever returns an "empty success" that could later look green (safety rule 2).
- **One parser path.** Live and replay both go `RawFetch → parse_raw → FeedResult`. A replayed day therefore behaves exactly like the live day, outages included.
- **One clock.** Only `clock.py` reads the wall clock. Replay uses `ReplayClock`, which moves through a recorded day at up to 10× speed.
- **The API decides nothing.** It serves the latest stored `CycleResult`. When no cycle has run yet, it answers 503, never an empty 200.
- **Age is computed twice.** The worker computes ages in replay time. The API re-ages them with the wall clock as `(valid_at − last_success) + (wall_now − written_at)`, so a dead worker shows as stale (ADR 0002).

---

## 2. Back end: `services/api/skycheck/`

### Foundation

| File | What it does |
|---|---|
| `contracts.py` | Every shared type, and the source of the generated TypeScript types. Main points: `worst()` takes the max severity (rule 3). The `SegmentStatus` validator rejects green unless there are no hits and a prediction exists, and rejects a non-red segment that has missing stations. `DecisionRequest` already enforces that an override needs a typed reason and a different supervisor (rule 6). `CycleResult` is what one worker run produces. |
| `clock.py` | The only module allowed to call `datetime.now()`. `SystemClock`, `ReplayClock` (at most 10× speed) and `FixedClock` for tests. |
| `config.py` | Every env var, through pydantic-settings, mirrored in `/.env.example`. Defaults: role `api`, source `replay`, `LLM_PROVIDER=mock`. |
| `core/thresholds.py` | Every cut-off, each with a `source` label (`FDOT plan p.26`, `FAA VFR/MVFR - CONFIRM`, `TEAM DEMO SETTING`). It is the only file in `core/` so far; `freshness.py`, `rules.py` and `geo.py` are the M2 work. |
| `hashing.py` | Canonical JSON + SHA-256 for decision snapshots (rule 7, used from M4). |

### Cycle, API and store

| File | What it does |
|---|---|
| `cycle.py` | `run_cycle` fetches all 7 feeds and builds a `FeedStatus` per feed and a `StationObs` for every assigned station. A feed that raises becomes `ok=False`, never "fine". `reage()` computes the age a reader sees (ADR 0002). CLI: `python -m skycheck.cycle --once`. |
| `api/main.py` | `create_app()`. Role `api` mounts the public `/api/health`, `/corridor`, `/freshness` and `/layers/{name}`. Role `worker` mounts `/internal/cycle` and the feed/station disable and enable switches. APScheduler runs only when `SKYCHECK_LOCAL_SCHEDULER=1`. |
| `api/runtime.py` | Worker wiring: source + clock + store. `build_clock` resumes replay time across Cloud Run cold starts, so replay time never goes backwards. The outage switches are saved in the store, so every instance honors them. |
| `api/export_openapi.py` | Writes `openapi.json`, which `pnpm gen:api` turns into TypeScript types. |
| `store/cycle_store.py` | `LocalCycleStore` (atomic file write), `GcsCycleStore` (the worker can write, the API can only read) and `MemoryCycleStore` for tests. |

### Ingest: `ingest/`

| File | What it does |
|---|---|
| `source.py` | The `Source` protocol, plus `RawRecord` and `FeedResult`. A failed result must carry an error and no records. |
| `raw.py` | `RawFetch`: one HTTP outcome, exactly as the recorder stores it. |
| `parse.py` | The single parser entry point for live and replay. |
| `aviationweather.py` | METAR/TAF/PIREP/CWA/G-AIRMET requests and parsers. An empty METAR, TAF or G-AIRMET answer counts as a failure; an empty PIREP or CWA answer is a valid "nothing issued". Holds the `STATIONS` list (9 stations). |
| `opensky.py` | OAuth or anonymous access, a daily credit budget and 429 handling. `states: null` counts as a failure, not as an empty sky. |
| `http.py` | Rate limiter, Retry-After handling and the fetcher. |
| `sources.py` | `LiveSource` (30 s cache) and `ReplaySource` (the latest recording at or before the requested time; a gap over the limit counts as an outage). Both can disable a whole feed or a single station. |
| `obs.py` | METAR JSON → `StationObs`. Unreadable visibility gives `None`, and no sky group gives `sky_reported=False`. CLR/SKC count as reported. It decides no colors. |
| `storage.py` | Local or GCS storage, plus the key layout `YYYY-MM-DD/<feed>/HHMMSSZ.json.gz`. |
| `recorder.py` | Saves raw feeds: weather every 5 min, traffic every 60 s. It is meant to run as a Cloud Run job. Failed fetches are recorded too, so an outage replays as an outage. |

### LLM: `llm/`

- `gemini.py` is the only module that touches the Gemini SDK.
  - It tries the Interactions API first and falls back to `generate_content`.
  - It never sends `temperature`, `top_p` or `top_k`.
  - Each call sends at most 2 requests.
  - Output is parsed strictly against the schema, and text is never repaired.
  - `MockProvider` gives deterministic answers, with corruption modes for checker tests.
  - `CachedLLM` caches by SHA-256 of the prompt version + input, and stores only results that passed the checker.
- `prompts/README.md` is the convention for versioned prompts. There are no prompts yet.

The `ml/` and `sim/` packages are empty so far.

---

## 3. Models lane and scripts

| File | What it does |
|---|---|
| `models/common/metar.py` | A raw METAR text parser for the IEM history. It repairs typos found in the archive and keeps missing fields as `None`. |
| `models/demo_day/screen.py` | Scores summer afternoons from 2 years of history. It chose **2026-06-18** as the demo day (ADR 0001). |
| `scripts/build_corridor.py` | Generates every file in `data/corridor/` from tables in the script. |
| `scripts/fetch_airspace.py` | Downloads FAA ADDS airspace once and clips it to the corridor → `airspace.geojson`, `troutes.geojson`. |
| `scripts/fetch_history.py` | Pulls 2 years of IEM METARs (about 214k rows) and summer PIREPs → `data/raw/iem/` and GCS. |

## 4. Data: `data/`

| Path | What it is |
|---|---|
| `corridor/` | The waypoints, the 4 routes, the segments, the entry/exit points, and `stations.json` (segment → stations). The STX segments are flagged as borrowing KLAL, KGIF and KBOW. |
| `fixtures/demo-day/metar.csv` | 190 METAR rows covering the demo day. |
| `fixtures/recordings/2026-11-26/` | A local recording that replay mode uses by default. |

## 5. Web: `apps/web/src/`

| File | What it does |
|---|---|
| `App.tsx` | The layout: banner, top bar, map, an empty side pane (flights arrive in M3), footer. |
| `components/PrototypeBanner.tsx` | The fixed banner. It has no close control (rule 8). |
| `components/TopBar.tsx`, `hooks/useFreshness.ts`, `lib/feedAge.ts` | One chip per feed. A chip is red on a request error, a missing feed, a stale feed, an unknown age, or freshness data more than 2 min old. Each chip shows local time and the UTC time. |
| `lib/feedThresholds.ts` | A copy of the server's freshness limits. It can only make a chip redder, never greener. |
| `components/CorridorMap.tsx`, `lib/corridorGeo.ts`, `hooks/useLayer.ts` | A MapLibre map with OpenFreeMap tiles. Segments are **gray** (no status yet), with airports, entry/exit points and the STX borrowed-station note. |
| `api/index.ts`, `api/types.ts` | Fetch helpers and the generated types. `fetchCorridor` exists, but nothing in the UI calls it yet. Wiring it in is the FE task in M2. |
| `e2e/m1.spec.ts`, `e2e/smoke.spec.ts` | Playwright: the page loads, shows the 4 routes and the banner, and the age label is visible. |
| `components/Footer.tsx` | Attribution for OpenSky and the map tiles. |

## 6. Infra, CI and tooling

| File | What it does |
|---|---|
| `infra/bootstrap.sh`, `deploy.sh`, `teardown.sh`, `lib.sh` | Every GCP resource comes from a script, and each script has `--dry-run`. There are separate service accounts for the API (read-only) and the worker. `infra/README.md` explains them. |
| `services/api/Dockerfile` | One image, used by the API, the worker and the recorder. |
| `cloudbuild.yaml` | CI/CD on `main`: tests → image → deploy the services → deploy the web app. |
| `firebase.json` | Hosting for `apps/web/dist`, with the `/api/**` rewrite to `skycheck-api`. |
| `.github/workflows/ci.yml` | ruff, mypy and pytest for the API; lint, typecheck and tests for the web app. |
| `.claude/agents/*`, `.claude/skills/*` | The lane subagents, `/milestone` and `/safety-audit`. |
| `docs/decisions/0001-demo-day.md` | Why the demo day is 2026-06-18. |
| `docs/decisions/0002-freshness-ages.md` | How feed ages are computed and judged. |
| `docs/m2-start.md` | Each lane's first steps for M2. |

---

## 7. Running costs on Google Cloud (approximate)

| Item | Cost |
|---|---|
| The 5-min cycle (`skycheck-cycle` → worker) | About 8,640 runs a month at ~20–27 s each. Close to the Cloud Run free tier: **under $1 a month**. |
| API | Scales to zero, so it is free at prototype traffic. `deploy.sh --judging` keeps one instance warm and bills idle time; use it only during judging. |
| Recorder job | Runs about 10 minutes out of every 10, so it is effectively always on: **roughly $45–50 a month**. Run it only while you need recordings. |
| Cloud SQL (`--with-sql`) | About $8–10 a month even when idle. Not used; the app uses SQLite and GCS. |

These are estimates from list prices. Check the pricing pages before relying on them.

## 8. Known open items

- `skycheck-recorder` Cloud Scheduler is enabled, but the Cloud Run job it calls is not deployed yet. Either deploy the job or pause the scheduler.
- One backend test, `test_cold_start_resumes_replay_time_without_going_backwards`, can fail on a machine whose local `.env` sets replay variables. The test's `Settings()` reads `.env`, so the test should be isolated from it. The other 323 offline tests pass, and the 31 web tests pass.
- The M0 and M1 review items that carry over into M2 are listed at the end of the M2 section in `docs/build-plan.md`.

## 9. Suggested reading order

1. `contracts.py`
2. `core/thresholds.py`
3. `cycle.py`
4. `ingest/sources.py` and `ingest/obs.py`
5. `api/main.py`
6. `apps/web/src/lib/feedAge.ts` and `components/CorridorMap.tsx`

Those files cover the whole flow, and they are the ones M2 builds on.
