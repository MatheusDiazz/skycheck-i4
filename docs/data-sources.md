# Data sources, Gemini and GCP notes (checked 2026-11-25)

The spec says its source details were written "from memory and must be confirmed". This file is that confirmation. Items marked **UNVERIFIED** still need a human to check them. Update this file whenever you learn more.

## Where reality differs from the spec

1. **aviationweather.gov keeps only 30 days of history.** Older `date=` requests return HTTP 400. Model training uses **Iowa Environmental Mesonet (IEM)** archives instead.
2. **OpenSky is OAuth2 client-credentials only** (basic auth is gone). Authenticated users get **1 hour** of state history. The long-term Trino archive is only for academic, government or authority users who apply. **Our own recorder (M0) is therefore the main source of past traffic.** Apply for research access on day 0 anyway.
3. **The FAA ADDS ArcGIS has an org-wide quota** (6,000 request units/min, and returns 429 when you go over it). **Download the airspace once, clip it to the corridor, commit it to `data/corridor/`**, and never query FAA live.
4. **adsb.lol** (ODbL, free keys) is the traffic fallback. airplanes.live is non-commercial and has no SLA.
5. The aviationweather `/api/data/airsigmet` and `isigmet` endpoints are marked **deprecated** in their OpenAPI spec. For convective hazards, use **CWA** + **G-AIRMET** + METAR present weather. Check the spec for the replacement endpoint (**UNVERIFIED**).

## Weather: aviationweather.gov Data API

- Docs: https://aviationweather.gov/data/api/ · OpenAPI: https://aviationweather.gov/data/schema/openapi.yaml
- No auth. **Send a custom User-Agent** (`SkyCheck-I4-prototype`, with no personal data). **Max 100 requests/min**, then 429 and possibly a block. Most endpoints return at most 400 entries. Poll from the worker only and cache the results. Never call it per browser.
- METAR: `https://aviationweather.gov/api/data/metar?ids=KTPA,KLAL,KISM,KMCO,KORL,KMLB,KTIX,KGIF,KBOW&format=json&hours=2`
- TAF: `/api/data/taf?ids=...&format=json`
- PIREP: `/api/data/pirep?bbox=27.5,-82.8,28.9,-80.4&age=3&format=geojson`
- CWA: `/api/data/cwa?hazard=ts&format=geojson` · G-AIRMET: `/api/data/gairmet?product=sierra&hazard=ifr&format=geojson`
- Bulk cache files (updated every minute), useful for the recorder: `https://aviationweather.gov/data/cache/metars.cache.csv.gz`, `tafs.cache.xml.gz`, `aircraftreports.cache.csv.gz`, `stations.cache.json.gz`
- Terms: NOAA/NWS data is normally US-government public domain (**UNVERIFIED**, no license page found).

## Weather history: IEM (training data and demo day)

- ASOS/METAR archive help: https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?help
- Example request for 2 years and 9 stations (18 station-years; the limit is 1,000 per request):
  `https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?station=TPA&station=LAL&station=ISM&station=MCO&station=ORL&station=MLB&station=TIX&station=GIF&station=BOW&data=metar&sts=2024-11-01T00:00Z&ets=2026-11-01T00:00Z&tz=Etc/UTC&format=onlycomma&report_type=3&report_type=4&latlon=yes`
- **Rate limit: 1 request/second per IP.** Pull the data once, then store it in GCS (`gs://$BUCKET/raw/iem/`).
- PIREP archive (from Dec 2000, incomplete, rough geolocation): `https://mesonet.agron.iastate.edu/cgi-bin/request/gis/pireps.py?sts=2025-06-01T00:00Z&ets=2025-09-30T00:00Z&artcc=_ALL&filter=1&lat=28.2&lon=-81.6&degrees=1.5&fmt=csv`. The 50 labeled PIREPs for the eval come from here. The Florida ARTCC is ZJX.
- **Verified on 2026-11-26** by `scripts/fetch_history.py` (run it from `services/api`: `uv run python ../../scripts/fetch_history.py [--upload gs://BUCKET/raw/iem/]`):
  - The single 18-station-year METAR request returned 214,186 rows (24 MB) covering 2024-11-01 to 2026-10-31. The columns are `station,valid,lon,lat,metar`, with `valid` in UTC and `station` as the 3-letter id.
  - KBOW is an AWOS that reports every 20 min. **Its visibility (and often sky) was missing in 74-93% of reports from July to September 2025** (`... AUTO 13017KT TS 26/25 A2997 RMK AO2 PWINO`). In every other month it is under 1.5%. Under safety rule 2 that turns the STX segments `NO_DATA`; see ADR 0001.
  - KLAL's archived METARs have **no remarks section**, so there are no `AO2`, `TSB/TSE` or `CB DSNT` groups.
  - The archive contains human typos such as `7 SM`, `10SMSM`, `<1/4SM`, `0VC002`, `BKN 005` and `TS-RA`. `models/common/metar.py` repairs them.
  - **The PIREP CSV is not RFC 4180.** REPORT text contains bare `"`, so read it with `csv.QUOTE_NONE`. The same report often appears twice under different PRODUCT_IDs, so de-duplicate it. Reports in this circle come from both ZJX and **ZMA** (the Melbourne area). Summer 2025 had 6,972 rows (June-July) and 8,012 rows (August-September). The example URL above ends on 09-30 00Z; the script uses `ets=2025-10-01`.
- **adsb.lol globe_history (verified 2026-11-26):** the repos are `adsblol/globe_history_2025` and `adsblol/globe_history_2026`. There is one release per UTC day per source: `vYYYY.MM.DD-planes-readsb-prod-0`, plus `-staging-0` and `-mlatonly-0`. Each release is a tar split into 2 GB parts (`.tar.aa`, `.tar.ab`, ...), 3-4.2 GB per summer day, and it begins with `./acas/` and `LICENSE-ODbL.txt`. The assets accept HTTP range requests. The per-aircraft trace layout inside the tar is **UNVERIFIED** (nothing has been fully downloaded yet).

## Traffic

| | OpenSky (primary) | adsb.lol (fallback) |
|---|---|---|
| Endpoint | `https://opensky-network.org/api/states/all?lamin=27.5&lomin=-82.8&lamax=28.9&lomax=-80.4` | `https://api.adsb.lol/v2/...` point/radius (paths **UNVERIFIED**; see api.adsb.lol/docs) |
| Auth | OAuth2 client credentials. Token: `https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token` (30-min tokens, Bearer) | Optional `x-api-key` |
| Limits | Credits per day: anonymous 400, registered 4,000, feeder 8,000. This bounding box costs 1 credit, so registered allows about 1 poll every 22 s | 500/day per IP with no key, 1,000 with a key; honor Retry-After on 429 |
| History | 1 h (authenticated). Trino only for researchers | Daily globe_history releases on GitHub |
| Terms | **Non-commercial / research**. Show attribution (terms page **UNVERIFIED**) | **ODbL**: show "© adsb.lol contributors, ODbL"; derived databases are share-alike |

The secrets live server-side in Secret Manager. One worker polls and every client reads from our API.

## Airspace: FAA ADDS (download once)

Download pattern: `https://adds-faa.opendata.arcgis.com/api/download/v1/items/<id>/geojson?layers=0` (data is on the 28-day AIRAC cycle; last update 2026-10-29). License: "The data provided is for public use."

| Dataset | Item id | Use |
|---|---|---|
| Class_Airspace (B/C/D/E) | `c6a62360338e408cb1512366ad61559e` | Airspace layer, conflict zones |
| ATS_Route | `acf64966af5f48a1a40fdbcb31238ba7` | T-routes: filter `TYPE_CODE='RNAV'` and `LEVEL_='L'` (T208, T210, T336, T339, T341, T343, T345, T347, T349, T353 and T491–T494 cross the corridor) |
| Special_Use_Airspace | `dd0d1b726e504137ab3c41b21835d05b` | Optional layer |
| National_Defense_Airspace_TFR_Areas | `33b0758a796f45aa9a88e733d686c5c1` | Optional layer |
| Airports | `e747ab91a11045e8b3f8a3efd093d3b5` | Waypoints |

`scripts/fetch_airspace.py` downloads the data, clips it to the bounding box `27.5,-82.8,28.9,-80.4` and writes `data/corridor/airspace.geojson` and `troutes.geojson`. The Class_Airspace field names are **UNVERIFIED** (the quota blocked the check).

## Waypoint coordinates (FAA US_Airport, WGS84)

| Ident | Name | Lat | Lon |
|---|---|---|---|
| TPA | Tampa Intl | 27.97547 | -82.53325 |
| LAL | Lakeland Linder Intl | 27.98764 | -82.01900 |
| GIF | Winter Haven Rgnl | 28.06292 | -81.75331 |
| BOW | Bartow Exec | 27.94336 | -81.78344 |
| ISM | Kissimmee Gateway | 28.28981 | -81.43708 |
| MCO | Orlando Intl | 28.42939 | -81.30899 |
| ORL | Orlando Exec | 28.54546 | -81.33293 |
| MLB | Melbourne Orlando Intl | 28.10275 | -80.64525 |
| TIX | Space Coast Rgnl | 28.51480 | -80.79923 |
| STX | SunTrax, Polk Pkwy (SR 570), Auburndale, **approx.** | 28.1193 | -81.8303 |

The SunTrax point is the center of the OSM polygon "SunTrax Testing Center". It is not an official FDOT coordinate, so show "approx." in segment detail.

## Gemini API

- SDK: `pip install google-genai` → `from google import genai; client = genai.Client()`. It reads `GEMINI_API_KEY`. The old `google-generativeai` package is deprecated, so do not use it.
- **Models** (from https://aistudio.google.com/docs/models; check again before the demo):
  - `GEMINI_MODEL_EXTRACT=gemini-3.5-flash-lite` for the PIREP reader (cheap and stable, has a free tier).
  - `GEMINI_MODEL_BRIEFING=gemini-4-hydrogen` for the briefing and Q&A (stable, recommended for new projects, has a free tier).
  - Avoid `gemini-2.5-*` (deprecated; re-routed from Dec 1, 2026).
- **The Interactions API (`client.interactions.create`) is now the recommended call.** `models.generate_content` is labeled legacy but still works. `llm/gemini.py` hides which one we use. Start with Interactions and keep `generate_content` as a fallback behind the same interface.
- **Structured output:** `response_format={"type":"text","mime_type":"application/json","schema": Model.model_json_schema()}` (Interactions), or `response_mime_type="application/json"` + `response_json_schema` (generate_content). Then run `Model.model_validate_json(...)`.
- **Schema limits:** `minItems`/`maxItems` are enforced. `minLength`, `maxLength`, `uniqueItems` and `min/maxProperties` are **silently ignored**. Deep or large schemas return 400. Keep schemas flat and **check again in code**.
- **The Gemini 3.6+ and Gemini 4 models ignore `temperature`/`top_p`/`top_k`** (deprecation warning now, 400 later), so do not send them. Determinism comes from:
  1. low thinking level;
  2. the schema;
  3. our checker;
  4. **caching the output by SHA-256 of (prompt version + facts)**, so a replayed demo gives the same briefing every time.

  `seed` has no documented effect (**UNVERIFIED**).
- Grounding with Google Search is not needed and not used. Our grounding is the fact-id list.
- Free-tier rate limits are per project: see https://aistudio.google.com/rate-limit (numbers **UNVERIFIED**).
- The enterprise / Vertex path for later: `GOOGLE_GENAI_USE_ENTERPRISE=True` + `GOOGLE_CLOUD_PROJECT` + `GOOGLE_CLOUD_LOCATION=global`. This uses the service account instead of an API key. (Whether the old `GOOGLE_GENAI_USE_VERTEXAI` still works is **UNVERIFIED**.)

## Google Cloud hosting

| Piece | Choice | Why |
|---|---|---|
| Front end | **Firebase Hosting**: Vite `dist/` with the rewrite `/api/** → Cloud Run skycheck-api` | One origin, no CORS, CDN, free tier. Note the 60 s timeout through the rewrite |
| Public API | **Cloud Run `skycheck-api`** (public, request-based billing, `min-instances=1` during judging) | Reads the latest cycle result from the DB |
| Cycle worker | **Cloud Run `skycheck-worker`**: same image, `--no-allow-unauthenticated`, `--timeout=300` | Scheduler OIDC needs a private service, and the cycle runs **inside the request**, so it is billed only while it runs |
| Schedule | **Cloud Scheduler** `*/5 * * * *` → `POST $WORKER_URL/internal/cycle` with OIDC (`--oidc-token-audience=$WORKER_URL`) | No in-process timers on Cloud Run |
| DB | **Cloud SQL Postgres** (smallest tier), `cloud-sql-python-connector` with `refresh_strategy="LAZY"`. SQLite locally | One SQLAlchemy code path. Firestore would be cheaper but means a second storage backend |
| Files | **Cloud Storage** `gs://${GCP_PROJECT}-skycheck/{raw,recordings,models,evals}` | Replay days, model artifacts |
| Secrets | **Secret Manager**, mounted with `--update-secrets=GEMINI_API_KEY=gemini-api-key:1` (**pin versions**, because values are read when an instance starts) | |
| Build | `gcloud run deploy --source` with **our own Dockerfile** (buildpacks don't detect FastAPI's entrypoint). Cloud Build trigger on `main` through a 2nd-gen GitHub connection | |

IAM: the runtime SA gets `roles/secretmanager.secretAccessor`, `roles/cloudsql.client` and `roles/storage.objectUser`. The scheduler SA gets `roles/run.invoker` on the worker only.
**UNVERIFIED:** Cloud Run / Cloud SQL prices and free tiers, the exact `gcloud builds triggers create github` flags, and the default `--attempt-deadline`.

## Hackathon dataset list ("SFO Hackathon Data.xlsx", reviewed 2026-11-26)

The organizers' list has 72 resources. Most are about SFO and the Bay Area, and **none provides weather, traffic or airspace data for I-4**, which is why the feeds above are needed. These are the ones we use:

| Resource | Use in SkyCheck | Status |
|---|---|---|
| Trajectory Clustering and Application to Airspace Monitoring (2010) | Method for the trajectory model (#3): clusters of past tracks, nearest-pattern prediction | The list links only to a ResearchGate figure. **A human needs to download the full text** to `docs/references/` |
| NASA TM-20220009974 "Dynamic Path Planning for AAM" | Method for conflict handling and "Suggest alternative" | Saved: `docs/references/nasa-dynamic-path-planning-aam.pdf` |
| Environmental Impacts Analysis of AAM, Tampa Bay | Pitch context (the only Florida study in the list) | Optional; the list's link is an expired signed URL |
| FAA Engineering Brief 105, Vertiport Design | Justifies where the corridor entry/exit points go | Optional |

Not used: the SFO operations, charges, utilities, noise and gate data; Bay Area transit and census data; FTA/BTS statistics; EV-charging and vertiport-spec documents. None of them bear on I-4 weather, traffic or dispatch decisions.
