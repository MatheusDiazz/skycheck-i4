# SkyCheck I-4

**Weather and traffic decision support for simulated air-taxi flights on Florida’s I-4 corridor.**

[Open the hosted demo](https://skycheck-i4-4311.web.app) · [Run locally](#getting-started-local) · [Read the demo script](docs/demo-script.md)

> **Prototype for the hackathon.** Air-taxi flights, schedules and positions are simulated and labeled `SIM`. Use SkyCheck for rehearsal and evaluation only.

SkyCheck shows a dispatcher which corridor segments need attention at the time a flight expects to reach them. It combines weather observations, forecasts and recorded aircraft tracks with deterministic rules. Gemini writes a briefing from verified facts, and the dispatcher records the decision. SkyCheck saves the evidence that was on screen when the decision was made.

## Try the demo

1. Open the hosted dashboard and select **Replay 2026-06-18** at **1×**. Replay is shared across visitors.
2. Click a corridor segment to see the weather and traffic advisory, the rules that fired and their sources. **Pause to inspect** freezes your browser’s view while the shared replay keeps running.
3. Open an upcoming simulated flight and choose **Generate briefing**. Click a source tag to inspect the evidence, or ask a follow-up about the route or an alternate departure time.
4. Choose a dispatcher identity and record a simulated **Hold** with a reason. Open the **Decision log** and export the one-page decision PDF. Yellow approvals require a reason and red overrides also require a separate supervisor.

SkyCheck covers Orlando–Tampa, Orlando–Space Coast, Orlando–SunTrax and Tampa–SunTrax. See the [product spec](docs/skycheck-spec.txt), [FDOT source plan](docs/fdot-aam-business-plan.pdf), [data sources](docs/data-sources.md) and [build plan](docs/build-plan.md) for implementation and evaluation details.

## Who uses it

| User | What they do |
|---|---|
| **Flight dispatcher** (e.g. SunTrax AAM HQ ops room) | Morning corridor check. Approve or Hold each departure. Watch for storms and traffic during flights. Every decision is logged with its reason. |
| **FDOT observer** | Uses **Replay** to rerun past days for the airspace-conflict exercises FDOT plans for late 2026. |

SkyCheck **never** approves, holds or reroutes a flight by itself.

## Features

- **Corridor map.** Each route segment is colored **Go / Caution / No-Go**. Layers: storm cells, live traffic with predicted paths, controlled airspace (Class B/C/D/E), low-altitude T-routes, corridor entry/exit points.
- **Time slider.** Now, +1 h, +2 h, +3 h. Weather advisories redraw for the selected horizon. Aircraft tracks and short-term traffic predictions appear at Now.
- **Flight queue.** Simulated (`SIM`) flights in departure order, each with its own status based on when it will be over each segment.
- **On-demand briefing.** Select **Generate briefing** for 4–6 plain sentences. Each sentence carries a source tag and the age of its data. Click a tag to see the raw METAR, PIREP or traffic record.
- **"Why red?"** Click a segment to see the exact rule that failed (e.g. *visibility 2 mi, minimum 3 mi*) and the % chance predicted over the next 3 h.
- **Traffic alerts.** A predicted conflict with an air taxi path, especially at entry/exit points, raises an alert with a **Seen** button.
- **Decisions.** Approve / Hold (with a reason) / Suggest alternative. Approving on a yellow segment needs a typed reason. Approving on a red segment also needs a supervisor to confirm. Each decision saves the exact data snapshot that was shown.
- **Ask a question.** For example "What changes if we leave at 3:30?". The answer uses only current facts, with sources.
- **Replay** a recorded day at up to 10× speed and pause locally to inspect. The **Accuracy** tab shows the evaluation results. The decision log exports a one-page PDF.

## How it works

Every 5 minutes the back end runs the same eight steps. **Plain code does all the math and the safety rules. AI does the predicting and the explaining.**

| # | Step | Done by |
|---|---|---|
| 1 | **Collect** METAR/TAF, PIREP/SIGMET and live aircraft positions | code |
| 2 | **Check freshness.** A report older than 90 min, or a missing station, makes that segment **red, "no data"** | code |
| 3 | **Work out timing.** When the aircraft is over each segment, at 120–200 mph | code |
| 4 | **Predict weather.** % chance that visibility or cloud ceiling drops below limits at the arrival time | ML model #1 (XGBoost) |
| 5 | **Read pilot reports.** Turn free text into `{place, altitude, hazard, severity}`, then validate it | LLM #2 (Gemini) + code validation |
| 6 | **Predict traffic.** Positions 2–10 min ahead, then a conflict check against air taxi paths | ML model #3 + code check |
| 7 | **Apply color rules.** Fixed thresholds; the LLM never picks a color | code |
| 8 | **Write the briefing** from an id-tagged fact list. Every number is checked against the facts; if any check fails, the plain fact list is shown instead | LLM #4 (Gemini) + code checker |

### Color rules (code, not AI)

| Color | Weather | Traffic |
|---|---|---|
| 🟢 Green | Visibility > 5 mi **and** ceiling > 3,000 ft, now and predicted | No predicted aircraft inside the alert zone |
| 🟡 Yellow | Visibility 3–5 mi, **or** ceiling 1,000–3,000 ft, **or** > 30% chance of dropping below limits, **or** no prediction available | An aircraft predicted to come near, or a gap in traffic coverage |
| 🔴 Red | Visibility < 3 mi, ceiling < 1,000 ft, thunderstorm within 20 mi, > 60% chance of dropping below limits *(team setting)*, **or stale/missing data from any station on the segment** | Predicted path inside the alert zone, **or traffic feed down/stale** |

The 3 mi visibility minimum comes from the FDOT plan (VFR). The other cut-offs follow VFR / MVFR categories and **must be confirmed against FAA rules before the demo**. The traffic alert zone (default 1 mi sideways, ±500 ft vertically) is a **team demo setting, not an FAA standard**, and the UI says so.

## Architecture

```
 Browser ──► Firebase Hosting (React + Vite + MapLibre static build)
                │  rewrite /api/**
                ▼
           Cloud Run: skycheck-api (public)  ── reads latest CycleResult ──┐
                                                                         │
 Cloud Scheduler ──OIDC, every 5 min──► Cloud Run: skycheck-worker (private, same image)
                                          ├─ ingest  aviationweather.gov · OpenSky/adsb.lol
                                          ├─ code    freshness · timing · rules · conflict
                                          ├─ ML      weather XGBoost · trajectory model
                                          └─ Gemini  PIREP reader · briefing writer
                                               │                       │
                                   Cloud SQL Postgres ◄────────────────┘   Cloud Storage
                                   cycle results, decisions,               recordings, raw history,
                                   alerts, briefing cache                  model artifacts, eval results
                                   Secret Manager: Gemini key, OpenSky creds, DB URL
```

| Layer | Choice |
|---|---|
| Front end | React + TypeScript + Vite, **MapLibre GL**, TanStack Query |
| Back end | Python 3.12, **FastAPI**, Pydantic v2, SQLAlchemy |
| Models | **XGBoost** / scikit-learn (weather), nearest-pattern / clustering (trajectories) |
| LLM | **Google Gemini API** via the `google-genai` SDK (Interactions API), with structured JSON output. Defaults: `gemini-3.5-flash-lite` for PIREP extraction and `gemini-4-hydrogen` for briefings. Set in config. |
| Storage | SQLite locally. **Cloud SQL for PostgreSQL** in the cloud (same SQLAlchemy models). Replay recordings and model files in **Cloud Storage**. |
| Hosting | **Firebase Hosting** (web). **Cloud Run** `skycheck-api` (public) + `skycheck-worker` (private). **Cloud Scheduler** runs the 5-min cycle. Images in **Artifact Registry**. Secrets in **Secret Manager**. Container builds run in **Cloud Build** and repository checks run in **GitHub Actions**. |

## Data: real vs simulated

| Data | Source | Real / Sim |
|---|---|---|
| METAR, TAF, PIREP, CWA, G-AIRMET | aviationweather.gov Data API (30-day history) | Real |
| Historical METARs and PIREPs (training, evals, demo day) | Iowa Environmental Mesonet (IEM) archives | Real |
| Live aircraft positions | OpenSky Network (OAuth2); adsb.lol fallback | Real |
| Past aircraft positions (replay, trajectory model) | Our own recorder, running from day 1 (OpenSky keeps only 1 h) | Real |
| Airspace shapes (Class B/C/D/E), T-routes | FAA ADDS open data (downloaded once, committed) | Real |
| Airport locations | FAA airport data | Real |
| Routes, speed (120–200 mph), range (250 mi), cruise altitude (1,000–3,000 ft) | FDOT AAM Business Plan | Real (plan) |
| Corridor lines and entry/exit points | Drawn by the team from the plan's maps | **Simulated** |
| Air taxi schedule and positions | Generated by the team | **Simulated** |

Stations: Tampa Intl (KTPA), Lakeland Linder (KLAL), SunTrax (*no station of its own; it borrows from KLAL and nearby airports, and the screen flags this*), Kissimmee Gateway (KISM), Orlando Intl (KMCO), Orlando Executive (KORL), Melbourne Orlando Intl (KMLB), Space Coast Regional (KTIX).

Verified endpoints, limits and terms (OpenSky is non-commercial; adsb.lol is ODbL and needs attribution) are in [`docs/data-sources.md`](docs/data-sources.md).

## Repository layout

```
apps/web/              React + MapLibre front end
services/api/          FastAPI back end
  skycheck/
    ingest/            feed clients (weather, traffic, airspace) + recorder
    core/              freshness, timing, rules, conflict — pure code, fully unit-tested
    ml/                model loading + inference (weather, trajectory)
    llm/               Gemini client, PIREP reader, briefing writer, number checker
    sim/               simulated SIM flight generator
    store/             SQLAlchemy models (decision log, snapshots)
    api/               HTTP routes
  tests/
models/                training scripts + evaluation (writes Accuracy results)
data/
  corridor/            routes.geojson, entry_exit.geojson, stations.json (committed)
  fixtures/            small recorded stormy afternoon for tests + demo (committed)
evals/                 labeled PIREPs, injection set, briefing cases
scripts/               one-off data pulls (history, airspace)
infra/                 cloudbuild.yaml, bootstrap/deploy scripts, firebase.json (Dockerfile lives in services/api/)
docs/                  spec, FDOT plan, build plan, data sources, ADRs
```

## Getting started (local)

Use Python 3.12 with [uv](https://docs.astral.sh/uv/) and the Node 20.19+ on the 20.x line or Node 22.12+. Install pnpm for the frontend.

From the repo root, seed the recorded June 18 scenario and start the API:

```bash
cd services/api
uv sync
uv run alembic upgrade head
SKYCHECK_ROLE=worker SKYCHECK_STORE=local SKYCHECK_SOURCE=replay \
  SKYCHECK_REPLAY_DATE=2026-06-18 SKYCHECK_REPLAY_START=2026-06-18T18:25:00Z \
  LLM_PROVIDER=mock uv run python -m skycheck.cycle --once
SKYCHECK_ROLE=api SKYCHECK_STORE=local SKYCHECK_SOURCE=replay \
  SKYCHECK_REPLAY_DATE=2026-06-18 LLM_PROVIDER=mock \
  uv run uvicorn skycheck.api.main:app --port 8000
```

In a second terminal from the repo root, start the worker so the replay keeps updating:

```bash
cd services/api
SKYCHECK_ROLE=worker SKYCHECK_STORE=local SKYCHECK_SOURCE=replay \
  SKYCHECK_REPLAY_DATE=2026-06-18 SKYCHECK_LOCAL_SCHEDULER=1 LLM_PROVIDER=mock \
  uv run uvicorn skycheck.api.main:app --port 8001
```

In a third terminal from the repo root, start the web app:

```bash
cd apps/web
pnpm install --frozen-lockfile
pnpm dev
```

Open [the local dashboard with the bundled map style](http://localhost:5173/?offline=1). The mock provider and committed replay recordings let you run this demo without API keys. To use Gemini locally, copy `.env.example` to `.env`, set `GEMINI_API_KEY`, and change `LLM_PROVIDER=mock` to `LLM_PROVIDER=gemini` in the API and worker commands.

## Deploying to Google Cloud

The full steps are in `infra/README.md` (created in build-plan milestone M0), and the verified details are in [`docs/data-sources.md`](docs/data-sources.md#google-cloud-hosting). In short:

```bash
export GCP_PROJECT=... GCP_REGION=us-east1
infra/bootstrap.sh     # enable APIs, bucket, Cloud SQL, secrets, service accounts (run once, human-approved)
infra/deploy.sh        # build image → skycheck-api (public) + skycheck-worker (private) → Firebase Hosting
                       # + Cloud Scheduler job skycheck-cycle (*/5, OIDC → worker /internal/cycle)
```

## Responsible AI

| Checklist item | How SkyCheck meets it | Where to see it |
|---|---|---|
| Facts grounded in cited sources | Every briefing sentence has a source tag; numbers are checked against the fact list | Click any briefing tag |
| Calculations in code, not the LLM | Timing, distances, colors and conflict checks are plain code | "Why red?" panel, `services/api/skycheck/core/` |
| Human makes the safety decision | Approve / Hold buttons; a red override needs a supervisor | Flight panel |
| Missing/stale data → safe default | Old or missing data turns the segment red, "no data" | Demo step 5 |
| Uncertainty and timestamps visible | % chance on predictions; age on every fact; feed freshness in the top bar | Top bar, briefing |
| Inputs validated, prompt injection tested | PIREP reader output must fit a fixed schema; injection test set | `evals/`, Accuracy tab |
| No secrets, little personal data | Keys in Secret Manager / `.env` (git-ignored); no passenger data; dispatcher names only in the decision log | This README |
| Simulated data labeled | `SIM` tags on air taxis and flight cards; banner | Map, flight queue |
| Test set run, accuracy reported | Accuracy tab with test dates and set sizes | Accuracy tab |
| Prototype disclaimer | Fixed banner on every screen | Top of screen |

## Testing and accuracy

The headline metric is the **missed-danger rate**: how often SkyCheck said green when the weather or traffic was actually unsafe.

| Part | Test set | Pass mark (team target) |
|---|---|---|
| Weather prediction | 1–2 years of corridor METARs, time-split, including summer storm season | Missed-danger rate lower than persistence ("assume it stays the same") |
| PIREP reader | 50 real PIREPs, hand-labeled | ≥ 90% read correctly |
| Prompt injection | 10 fake PIREPs with hidden instructions | 0 of 10 change a color or the advice |
| Traffic prediction | 3–5 replayed days + staged close calls | All staged close calls caught |
| Briefing writer | 30 flight situations, including missing data | 100% tagged, 0 wrong numbers |
| Safe defaults | Unplug each feed in turn | Every affected segment turns red |

## Team

| Role | Owns |
|---|---|
| **Front end** | Map, flight queue, flight panel, time slider, layers |
| **Data** | Feeds, freshness, recordings, SIM flights, GCP infra |
| **Models** | Weather + trajectory models, test sets, Accuracy tab |
| **LLM & safety** | Gemini briefing writer, PIREP reader, number checker, injection tests, pitch |

## Demo (5 minutes)

It runs on a recorded stormy afternoon. The script is in [`docs/build-plan.md`](docs/build-plan.md#demo-script).

## Disclaimer

This is a hackathon research prototype. It is not certified, not reviewed by the FAA, and not for operational use. Do not use it to make real flight decisions.
