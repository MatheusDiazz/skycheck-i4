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
- METAR: `https://aviationweather.gov/api/data/metar?ids=KTPA,KLAL,KISM,KMCO,KORL,KMLB,KTIX,KGIF,KBOW&format=json&hours=4` (4 h: the weather model reads up to 3 h of history from this payload)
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

**How the cycle uses traffic (M6, ADR 0008).** HTTP 429 gives `rate limited, retry after N s` (N from `Retry-After` or `X-Rate-Limit-Retry-After-Seconds`) and calls stay paused until then. A snapshot older than 120 s (`TRAFFIC_GAP_AGE`) is a yellow coverage gap; down or older than 360 s is red NO_DATA. Tracks keep the last 6 min of fixes, aircraft above 10,000 ft or on the ground are dropped, at most 300 tracks. The adsb.lol demo pack carries `archive:adsb.lol/...` URLs, which select the "traffic recorded <date> (adsb.lol globe_history, ODbL)" label. Verified offline against the demo pack: 151 aircraft at 2026-06-18T18:30Z after filtering.

## Airspace: FAA ADDS (download once)

Download pattern: `https://adds-faa.opendata.arcgis.com/api/download/v1/items/<id>/geojson?layers=0` (data is on the 28-day AIRAC cycle; last update 2026-10-29). License: "The data provided is for public use."

| Dataset | Item id | Use |
|---|---|---|
| Class_Airspace (B/C/D/E) | `c6a62360338e408cb1512366ad61559e` | Airspace layer, conflict zones |
| ATS_Route | `acf64966af5f48a1a40fdbcb31238ba7` | T-routes: filter `TYPE_CODE='RNAV'` and `LEVEL_='L'` (T208, T210, T336, T339, T341, T343, T345, T347, T349, T353 and T491–T494 cross the corridor) |
| Special_Use_Airspace | `dd0d1b726e504137ab3c41b21835d05b` | Optional layer |
| National_Defense_Airspace_TFR_Areas | `33b0758a796f45aa9a88e733d686c5c1` | Optional layer |
| Airports | `e747ab91a11045e8b3f8a3efd093d3b5` | Waypoints |

`scripts/fetch_airspace.py` downloads the data, clips it to the bounding box `27.5,-82.8,28.9,-80.4` and writes `data/corridor/airspace.geojson` and `troutes.geojson`. **Verified 2026-11-26 by running the script.**

- The download URL pattern works: it 302-redirects to `hub.arcgis.com/api/v3/datasets/<id>_0/downloads/data?format=geojson`, and a plain GET (httpx `follow_redirects=True`) returns GeoJSON directly (no async job). Class_Airspace is the national set: **569 MB, 6,041 features, about 35 s**. ATS_Route is 31 MB, 18,445 features.
- **Class_Airspace fields:** `OBJECTID, GLOBAL_ID, IDENT, ICAO_ID, NAME, CLASS, TYPE_CODE, LOCAL_TYPE, MIL_CODE, LEVEL_, UPPER_VAL/UPPER_UOM/UPPER_CODE/UPPER_DESC, LOWER_VAL/LOWER_UOM/LOWER_CODE/LOWER_DESC, WKHR_CODE/WKHR_RMK, CITY, STATE, COUNTRY, ADHP_ID, SECTOR, COMM_NAME, CONT_AGENT, DST, GMTOFFSET, ONSHORE, EXCLUSION, PACIFIC, US_AREA/US_HIGH/US_LOW/AK_HIGH/AK_LOW, Shape__Area, Shape__Length`. Altitudes are `*_VAL` with `*_UOM` (`FT`) and `*_CODE` (`SFC`, `MSL`, `AGL`).
- In the corridor bbox it has 71 polygons: `CLASS` B (14), C (4), D (16), E (E2 3, E4 6, E5 25), A (1), plus 2 `TYPE_CODE='MODE-C'` rings, which have **no `CLASS`** (null). Every row has `TYPE_CODE`, and `LOCAL_TYPE` gives the subtype (`CLASS_B`, `MODE C`, ...).
- **ATS_Route fields:** `IDENT, TYPE_CODE, LEVEL_, STATUS, DIRECTION, STARTPT_ID, ENDPT_ID, MEA_E_VAL/MEA_W_VAL (+UOM), MOCA_VAL, MAA_VAL, TRUETRK, MAGTRK, LENGTH_VAL, ...`. The filter `TYPE_CODE='RNAV' and LEVEL_='L'` leaves 70 segments in the bbox. Their `IDENT` values are exactly T208, T210, T336, T339, T341, T343, T345, T347, T349, T353 and T491–T494.
- Output after clipping with shapely and rounding to 1e-5 degrees: `airspace.geojson` 2.9 MB, `troutes.geojson` 0.09 MB. Both are committed.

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
**Verified with `--help` on gcloud SDK 594.0.1 (2026-11-26; flags exist, nothing was run against a project):**
- `gcloud builds triggers create github --repository=projects/*/locations/*/connections/*/repositories/* --branch-pattern=REGEX --build-config=PATH [--name --region --service-account=projects/P/serviceAccounts/SA --substitutions]`. The 2nd-gen connection is made with `gcloud builds connections create github NAME --region` and `gcloud builds repositories create NAME --connection --region --remote-uri`.
- `gcloud scheduler jobs create|update http`: `--schedule --uri --http-method --attempt-deadline --time-zone (default Etc/UTC) --message-body`, and exactly one of `--oidc-service-account-email` + `--oidc-token-audience` or `--oauth-service-account-email` (+ `--oauth-token-scope`, default cloud-platform). Google APIs on `*.googleapis.com` (the Cloud Run Admin API `jobs:run` call) need the OAuth form, not OIDC.
- `gcloud run deploy`: `--[no-]allow-unauthenticated --service-account --timeout --memory --min-instances --max-instances --concurrency --update-secrets --update-env-vars --add-cloudsql-instances`. `gcloud run jobs deploy`: `--task-timeout --max-retries --tasks --command --args --set-cloudsql-instances --update-secrets`. `gcloud run jobs add-iam-policy-binding` exists (`roles/run.invoker`).
- `gcloud sql instances create`: `--edition=enterprise|enterprise-plus`; on Enterprise `--tier=db-f1-micro|db-g1-small` selects a shared-core machine; `--no-backup`, `--availability-type`, `--storage-size` exist.
- firebase-tools 15.37: has `hosting:clone` and `hosting:disable --force`; there is **no** `hosting:rollback` command.

**Still UNVERIFIED:** Cloud Run / Cloud SQL prices and free tiers, the default `--attempt-deadline` (the help text does not state one), that `run.invoker` on a job is enough for the Admin API `jobs:run` call, and whether firebase-tools can deploy from Cloud Build using Application Default Credentials.

## Hackathon dataset list ("SFO Hackathon Data.xlsx", reviewed 2026-11-26)

The organizers' list has 72 resources. Most are about SFO and the Bay Area, and **none provides weather, traffic or airspace data for I-4**, which is why the feeds above are needed. These are the ones we use:

| Resource | Use in SkyCheck | Status |
|---|---|---|
| Trajectory Clustering and Application to Airspace Monitoring (2010) | Method for the trajectory model (#3): clusters of past tracks, nearest-pattern prediction | The list links only to a ResearchGate figure. **A human needs to download the full text** to `docs/references/` |
| NASA TM-20220009974 "Dynamic Path Planning for AAM" | Method for conflict handling and "Suggest alternative" | Saved: `docs/references/nasa-dynamic-path-planning-aam.pdf` |
| Environmental Impacts Analysis of AAM, Tampa Bay | Pitch context (the only Florida study in the list) | Optional; the list's link is an expired signed URL |
| FAA Engineering Brief 105, Vertiport Design | Justifies where the corridor entry/exit points go | Optional |

Not used: the SFO operations, charges, utilities, noise and gate data; Bay Area transit and census data; FTA/BTS statistics; EV-charging and vertiport-spec documents. None of them bear on I-4 weather, traffic or dispatch decisions.

## Verified while building the M0 recorder (2026-11-26)

- **aviationweather (all 200, no auth):** `metar` (JSON list; fields `icaoId, obsTime (epoch s), reportTime, rawOb, visib, clouds[{cover,base}], fltCat, ...`), `taf` (JSON list; `issueTime`, `rawTAF`, `fcsts[]`), `pirep` (GeoJSON; `properties.rawOb`, `obsTime` ISO), `cwa?hazard=ts` (GeoJSON, was an empty FeatureCollection; CWA property names are still **UNVERIFIED**), `gairmet` (GeoJSON; `properties.hazard/issueTime/validTime/forecast`).
- **G-AIRMET without a `hazard` filter returns all hazards in one call** (59 features, 40 KB; hazards IFR, MT_OBSC, TURB-HI, TURB-LO, LLWS, SFC_WND, ICE, FZLVL, M_FZLVL). There is **no thunderstorm G-AIRMET hazard**, so thunderstorms come from CWA and METAR present weather. The recorder stores the unfiltered feed.
- **Station coverage differs from the plan:** only 6 of the 9 stations have a TAF (KTPA, KLAL, KISM, KMCO, KMLB, KTIX). **KTIX (Space Coast Rgnl) had no METAR for about 6 h overnight** (its last report was 01:47Z; its 24 h history had 16 reports). The `MCO-TIX` segment will therefore be red `NO_DATA` at night, which is the correct safe default. Use a daytime demo day. KGIF, KBOW and KORL report every 15-20 min.
- **OpenSky anonymous:** `states/all` for the bbox returns HTTP 200 with `X-Rate-Limit-Remaining` (398 on the first call). An OAuth2 call was not made (no credentials in this session). The 429 header `X-Rate-Limit-Retry-After-Seconds` comes from OpenSky's docs and is **UNVERIFIED** here; the client also honors the standard `Retry-After`. A 3 a.m. snapshot had only 2-3 aircraft, so "no aircraft" (`states: null`) is treated as a feed failure.
- **Recording layout:** `<out>/YYYY-MM-DD/<feed>/<HHMMSS>Z.json.gz`, gzip'd JSON `{feed,url,fetched_at,ok,http_status,error,content_type,payload}`. A full weather+traffic round is about 32 KB gzipped at night. Weather every 5 min costs 5 requests per cycle (limit 100/min).
- **OpenSky budget in the recorder:** the traffic interval is raised to `86400 / daily_credits` seconds (216 s anonymous, 21.6 s registered), so `--traffic-interval 60` is only honored with credentials.

## CWA, G-AIRMET and TAF parsing (M2)

Code: `services/api/skycheck/ingest/hazards.py` (areas) and `aviationweather.parse_taf` (records).

- **G-AIRMET** (verified on the recorded 2026-11-26 payload): GeoJSON features with `properties.hazard` (IFR, MT_OBSC, TURB-HI, TURB-LO, ICE, LLWS, SFC_WND, FZLVL, M_FZLVL), `issueTime`, `validTime`, `forecast`. Each feature is a snapshot valid **at** `validTime`. Snapshots are 3 h apart, so SkyCheck treats one as in force on `[validTime, validTime + 3 h)`. FZLVL/M_FZLVL are LineStrings (level lines) and are skipped on purpose. Hazards normalize to `ifr` (IFR, MT_OBSC), `turb` (TURB-*), `ice`, and others lowercase. There is no thunderstorm G-AIRMET.
- **CWA**: property names are **still UNVERIFIED** (no active CWA in any recording). The parser accepts `hazard`, `validTimeFrom`, `validTimeTo` (epoch seconds or ISO). A CWA without a hazard name counts as `ts` (we query `hazard=ts`). One without times counts as in force. Both choices are the cautious ones. Verify against a live CWA when one is issued.
- **Fail-safe:** a CWA/G-AIRMET record whose geometry is not a valid Polygon/MultiPolygon (other than the FZLVL lines) marks that **feed** failed, so every segment is red `NO_DATA`. A dropped storm polygon would look like "no storm".
- Only areas in force at the cycle time whose bounding box overlaps the corridor box (27.5,-82.8,28.9,-80.4) plus 0.5 degrees are kept (`CycleResult.hazards`).
- **TAF**: `taf:ICAO:YYYYmmddHHMMZ` records keep the whole JSON (`rawTAF`, `fcsts[]`). M2 colors do not use TAF, but a failed TAF feed is red `NO_DATA` (rule 2: a feed fails).
- Raw evidence: every METAR/CWA/G-AIRMET record a fact cites is copied into `CycleResult.raw` and served by `GET /api/raw/{ref}`.

## Demo-day replay pack, 18 June 2026 (built 2026-11-27)

The pack is `data/fixtures/demo-day/recordings/<date>/<feed>/<HHMMSS>Z.json.gz`: the recorder's layout, so `ReplaySource("data/fixtures/demo-day/recordings")` reads it unchanged (`data/recordings/` is git-ignored, so the committed copy lives under `fixtures`). It covers **2026-06-18 12:00Z to 2026-06-19 04:00Z**: weather snapshots every 5 min, traffic every 60 s, 1,924 files, about 5.8 MB. `scripts/build_demo_day.py` builds it (commands are in its docstring; ADR 0003 has the design). Every `RawFetch.url` starts with `archive:` (reconstructed, never live) and the traffic URL carries "© adsb.lol contributors, ODbL".

| Feed | Source (verified 2026-11-27) | Status |
|---|---|---|
| metar | `data/fixtures/demo-day/metar.csv` (IEM ASOS, ADR 0001), converted to the AWC JSON shape with `models/common/metar.py`; `rawOb` is the archive text. Snapshot at t = reports observed in (t-2 h, t]. | real, 191 snapshots (none before the first report at 12:09Z) |
| taf | IEM AFOS text: `https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py?pil=TAFTPA&sdate=2026-06-17T06:00Z&edate=2026-06-19T05:00Z&fmt=text&order=asc&limit=500`. **`limit` is required** (the default returns 1 product). The raw text is decoded into the AWC JSON shape (`rawTAF`, `issueTime`, `validTimeFrom/To`, `fcsts[]`). Snapshot at t = newest TAF per station issued <= t and still valid. | real for KTPA, KLAL, KISM, KMCO, KMLB, KTIX. **No TAF exists for KORL, KGIF, KBOW** (IEM answers `ERROR: Could not Find: TAFORL`), so they show as `missing_stations`. |
| pirep | `https://mesonet.agron.iastate.edu/cgi-bin/request/gis/pireps.py?sts=2026-06-18T10:00Z&ets=2026-06-19T04:00Z&fmt=csv`. The `lat/lon/distance` parameters are **ignored** (the answer is CONUS-wide, 4,136 rows), so the script clips to the live bbox `27.5,-82.8,28.9,-80.4` (60 reports). IEM has no receipt time, so `receiptTime` = observation minute. Snapshot at t = reports observed in [t-90 min, t]. | real; an empty list is a valid answer (the archive covers the date) |
| cwa | `https://mesonet.agron.iastate.edu/cgi-bin/request/gis/cwas.py?year1=2026&month1=6&day1=18&hour1=0&minute1=0&year2=2026&month2=6&day2=19&hour2=6&minute2=0&format=csv` returns a **zipped shapefile** (even for `format=geojson`): polygon + `CENTER, ISSUE, EXPIRE, PROD_ID, NARRATIV, NUMBER`. The script reads the .shp/.dbf with the standard library, keeps TS CWAs whose polygon touches the corridor bbox and emits AWC-style GeoJSON. Snapshot at t = issued <= t < expiry. | real. Only 2 of 34 CWAs of the day touch the corridor box: ZMA 301 (16:29-17:25Z, Tampa Bay) and ZMA 602 (00:01-01:00Z). Property names are **ours** (the live CWA names are still UNVERIFIED). |
| gairmet | **No public archive found.** IEM has no G-AIRMET endpoint (`gairmets.py`, `g_airmets.py`, `gairmet.py` are 404; `/json/gairmet.py` is only the API docs page) and aviationweather.gov keeps no history. | **not available**: every 5-min snapshot is a failed `RawFetch` with error "gairmet: not archived for replay date 2026-06-18 ...". See ADR 0003 for what that does to the corridor colors. |
| traffic | adsb.lol `globe_history_2026` releases `v2026.06.18-planes-readsb-prod-0` and `v2026.06.19-planes-readsb-prod-0` (each two parts, 3.7 GB; download took about 1 minute). Coverage over central Florida **verified**: 2,932 aircraft in the corridor box over the 16 h. | real; converted to OpenSky `/states/all` (17-field state vectors, metres and m/s). |

**adsb.lol trace layout (verified).** The tar (parts joined with `cat`) holds `./traces/<xx>/trace_full_<icao24>.json`, each a **gzip file** (despite the `.json`) containing JSON `{icao, r, t, desc, timestamp, trace: [...]}`. `timestamp` is the UTC midnight of the release (epoch seconds, float). A trace row is `[seconds_since_timestamp, lat, lon, alt_baro_ft | "ground", gs_kt, track_deg, flags, baro_rate_fpm, detail_dict | null, source, geom_alt_ft, geom_rate, ias, roll]`. Only some rows carry `detail_dict`; its `flight` (callsign) and `squawk` are carried forward. A full day has about 66,500 traces (a global feed), of which about 2,700 touch the corridor box. One release holds one UTC day, so 00Z-04Z comes from the next day's release. The script streams the tar in memory with size caps and never unpacks it to disk.

**Traffic conversion rules.** A state vector at snapshot time t uses the latest real trace point at or before t that is at most 30 s old; otherwise the aircraft is left out of that snapshot (no interpolation across the future, no invented positions). `time_position` = `last_contact` = that point's time. Altitude feet -> metres (on-ground aircraft have `baro_altitude: null`, `on_ground: true`), knots -> m/s, ft/min -> m/s, `origin_country` = "Unknown" (adsb.lol has none), `position_source` = 0.

**Counts (17:00Z-24:00Z):** 1,773 aircraft in the corridor box; 1,290 of them airborne below 5,000 ft at some point; **79 airborne below 5,000 ft within 10 NM of the STX entry point** (`-81.810639, 28.127826`); at most **8 at the same moment**. Snapshots hold 185 aircraft at 12:00Z, 174 at 17:00Z, 163 at 18:30Z, 141 at 21:00Z, 76 at 23:59Z and 32 at 03:59Z. These are real general-aviation and airline aircraft, not air taxis; SIM air taxis stay `sim: true`.

**Rebuild** (from the repo root):
```bash
uv run --project services/api python scripts/build_demo_day.py fetch                 # IEM sources -> data/fixtures/demo-day/sources/
uv run --project services/api python scripts/build_demo_day.py fetch-adsb --adsb-dir "$SCRATCH/adsblol" --next-day
uv run --project services/api python scripts/build_demo_day.py extract-traffic --adsb-dir "$SCRATCH/adsblol" --next-day --tracks "$SCRATCH/tracks.json.gz"
uv run --project services/api python scripts/build_demo_day.py build --tracks "$SCRATCH/tracks.json.gz"
```
`build` alone (no `--tracks`) rebuilds the five weather feeds from the committed sources and is byte-identical to the committed files (tested).


## Weather model history (M5)

The model needs the last ~3 h of METARs per station. No state is kept between cycles (Cloud Run is
stateless, replay must be deterministic): the history is **inside the METAR payload**. The live
request asks `hours=4` (still one request per cycle). The demo-day pack's METAR snapshots carry the
same 4 h look-back (`scripts/build_demo_day.py`, `METAR_LOOKBACK`; only the METAR files were
rebuilt, TAF/PIREP/CWA/G-AIRMET are byte-identical). `forecast.history_from_metars` parses every
record with `obs_from_awc_json`. The older test fixtures (`recordings/2026-11-26`, 2 h) give the
model less history; KTIX has no METAR there, so MCO-TIX is NO_PREDICTION. The artifact path is
`WEATHER_MODEL_PATH` (default `models/artifacts/weather-v1`, copied into the Docker image).
