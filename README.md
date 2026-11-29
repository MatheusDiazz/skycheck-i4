# SkyCheck I-4

**Go/No-Go Briefer + Corridor Conflict Monitor for air taxis on Florida's I-4 corridor.**

> ⚠️ **Prototype. Not for real flight decisions.** All air taxi flights, schedules and positions are **simulated** and labeled `SIM`. Weather, traffic and airspace data are real public data.

Before and during every flight, SkyCheck shows an air taxi dispatcher one screen that answers two questions:

1. **Is the weather safe along the route, now and when the aircraft gets there?**
2. **Is anything else flying where our aircraft is about to be?**

> *The AI predicts and explains; the code checks; the human decides.*

It covers the four first routes in FDOT's *Advanced Air Mobility Business Plan* (Nov 2025): **Orlando–Tampa, Orlando–Space Coast, Orlando–SunTrax and Tampa–SunTrax**. FDOT expects commercial service to start around December 2026 under visual flight rules (VFR). That makes weather and see-and-avoid the two biggest daily risks.

- Full product spec: [`docs/skycheck-spec.pdf`](docs/skycheck-spec.pdf) (text copy: [`docs/skycheck-spec.txt`](docs/skycheck-spec.txt))
- Source plan: [`docs/fdot-aam-business-plan.pdf`](docs/fdot-aam-business-plan.pdf)
- Build plan and milestones: [`docs/build-plan.md`](docs/build-plan.md)
- Instructions for AI coding agents: [`AGENTS.md`](AGENTS.md)
- M5 implementation and measured limitations: [`docs/m5-weather-model.md`](docs/m5-weather-model.md).
  Training/evaluation/inference code is implemented locally; the first calibrated
  candidate fails the missed-danger release gate and remains disabled. GCS,
  worker/API wiring and the forecast slider are still pending.

---

## Who uses it

| User | What they do |
|---|---|
| **Flight dispatcher** (e.g. SunTrax AAM HQ ops room) | Morning corridor check. Approve or Hold each departure. Watch for storms and traffic during flights. Every decision is logged with its reason. |
| **FDOT observer** | Uses **Replay** to rerun past days for the airspace-conflict exercises FDOT plans for late 2026. |

SkyCheck **never** approves, holds or reroutes a flight by itself.

## Features

- **Corridor map.** Each route segment is colored **Go / Caution / No-Go**. Layers: storm cells, live traffic with predicted paths, controlled airspace (Class B/C/D/E), low-altitude T-routes, corridor entry/exit points.
- **Time slider.** Now, +1 h, +2 h, +3 h. Colors and traffic redraw to the predicted picture at that time.
- **Flight queue.** Simulated (`SIM`) flights in departure order, each with its own status based on when it will be over each segment.
- **Briefing.** 4–6 plain sentences. Each sentence carries a source tag and the age of its data. Click a tag to see the raw METAR, PIREP or traffic record.
- **"Why red?"** Click a segment to see the exact rule that failed (e.g. *visibility 2 mi, minimum 3 mi*) and the % chance predicted over the next 3 h.
- **Traffic alerts.** A predicted conflict with an air taxi path, especially at entry/exit points, raises an alert with a **Seen** button.
- **Decisions.** Approve / Hold (with a reason) / Suggest alternative. Approving on a yellow segment needs a typed reason. Approving on a red segment also needs a supervisor to confirm. Each decision saves the exact data snapshot that was shown.
- **Ask a question.** For example "What changes if we leave at 3:30?". The answer uses only current facts, with sources.
- **Replay** a real past day at up to 10× speed, with simulated air taxis. **Accuracy** tab. **Export** a one-page PDF report.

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
| Hosting | **Firebase Hosting** (web). **Cloud Run** `skycheck-api` (public) + `skycheck-worker` (private). **Cloud Scheduler** runs the 5-min cycle. Images in **Artifact Registry**. Secrets in **Secret Manager**. CI/CD with **Cloud Build**. |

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

Prerequisites: Python 3.12 with [`uv`](https://docs.astral.sh/uv/), Node 20+ with `pnpm`, and the `gcloud` CLI for deploys.

```bash
cp .env.example .env          # add GEMINI_API_KEY (and OpenSky creds if you have them)

# back end
cd services/api
uv sync
uv run pytest
uv run uvicorn skycheck.api.main:app --reload     # http://localhost:8000/docs

# front end
cd apps/web
pnpm install
pnpm dev                                          # http://localhost:5173
```

**Offline / demo mode.** Set `SKYCHECK_SOURCE=replay` and `SKYCHECK_REPLAY_DATE=<recorded date>`. The whole app then runs from `data/fixtures/` with no network. The demo always runs this way, so it does not depend on the day's weather or the venue wifi.

**LLM mock.** Set `LLM_PROVIDER=mock` to run the tests and UI without a Gemini key.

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

The M2 deterministic weather rules have an offline regression evaluator:
`uv run --project services/api python -m evals.weather_rules` from the repository
root. It writes dated results and a confusion matrix to
`evals/results/weather_rules.json`. See
[`docs/models-work-and-integration.md`](docs/models-work-and-integration.md) for
Matheus's task mapping, design pattern, DATA/LLM integration and test commands.
These synthetic policy checks are separate from M5 forecast accuracy.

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
