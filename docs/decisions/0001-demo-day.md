# 0001: Demo day: 18 June 2026 (storm at Lakeland 2:30 p.m., Orlando by evening)

- **Status:** accepted 2026-11-26 by the project owner (demo day 2026-06-18)
- **Date:** 2026-11-26
- **Lane / author:** models (ml-engineer agent)

## Context

The demo runs in replay mode on a recorded summer afternoon with a thunderstorm crossing I-4 (build plan M0, "Demo day chosen"; demo script steps 2-4). November has no such weather, and OpenSky keeps only 1 h of traffic history for us (build plan Risks, "Historical traffic for the demo day"). The day must:

- show TS at KLAL with TS at KTPA or KMCO within 2 h, between 2 and 6 p.m. local;
- start mostly green and change color over the afternoon (KLAL below VFR minimums while the other stations are VFR earlier);
- not be red `NO_DATA` by accident. Safety rule 2 turns a segment red when **any** assigned station's latest METAR is older than 90 min or lacks visibility or sky condition. The STX segments borrow KLAL, KGIF and **KBOW**;
- have past traffic we can replay.

**Data.** `scripts/fetch_history.py` pulled IEM on 2026-11-26 with one METAR request (9 stations, 2024-11-01 to 2026-11-01, routine + specials, 18 station-years). It returned **214,186 rows** from 2024-11-01 00:15Z to 2026-10-31 23:56Z: BOW 55,183 (AWOS, every 20 min), GIF 22,373, LAL 21,624, MLB 21,957, ISM 21,408, TPA 20,672, ORL 20,347, MCO 19,826, TIX 10,796. Only one row could not be parsed. Two PIREP requests (June-July and August-September 2025, within 1.5° of 28.2,-81.6) returned 6,972 + 8,012 rows. The manifest with SHA-256 hashes is `data/raw/iem/manifest.json` (git-ignored).

**Method.** `uv run --project services/api python -m models.demo_day.screen` parses every METAR with `models/common/metar.py`. For each day of June to September (2025 and 2026), it looks at the 2-6 p.m. America/New_York window (18-22Z, EDT) plus or minus 2 h. **Required:** TS or VCTS at KLAL in the window, and TS at KTPA or KMCO within 2 h of it. That gives **63 candidate afternoons**. The ranking score:

| Term | Points |
|---|---|
| TS at KLAL (VCTS only) | +3 (+1) |
| TS at TPA / MCO within 2 h | +1 each |
| KLAL below 3 SM / 1,000 ft in the window | +3, plus minutes below / 60 (capped at 2) |
| All 9 stations VFR, no TS, in the 2 h before 2 p.m. | +2 |
| Order of first TS along I-4 inland (TPA LAL BOW GIF ISM ORL MCO), \|Spearman ρ\| ≥ 0.7 vs longitude | +2 |
| Stations with TS/VCTS; stations below minimums | +0.5 each; +0.25 each |
| "Demo fit": no station hazardous at 2:40 p.m. and KLAL hazard 3:00-4:10 p.m. (the script's timing) | +3 |
| Rule-2 `NO_DATA` station-minutes from 1 p.m. to 6 p.m. (stale > 90 min, or vis/sky missing) | −1 per hour (cap −6) |
| KTPA/KLAL/KMCO reporting gap > 1.5 h | −2 each |

The 3 SM and 1,000 ft cut-offs are the VFR minimums from the build plan, used **only to rank days**. The product's thresholds will live in `core/thresholds.py`, which does not exist yet. The score is a ranking aid. The choice below was made by reading the reports.

## Evidence

Top 5 by score, plus the best match for the demo script's timing (rank 6). Times are Z, and EDT is Z − 4 h. "Hazard" means TS, VCTS, or below minimums.

| # | Date | Score | KLAL first hazard (local) | KLAL below | TS at TPA / MCO | VFR before 2 p.m. | Order (ρ) | Hazardous at 2:40 p.m. | Rule-2 NO_DATA | adsb.lol prod-0 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | **2026-06-18** | 16.33 | 1830Z +TSRA 2SM 27035G49KT (2:30 p.m.) | 20 min | TPA 1853Z / MCO 2328Z | yes | W→E (0.81) | LAL, BOW | none | 3.69 GB, 2 parts |
| 2 | 2026-08-14 | 14.75 | 1850Z VCTS, 1950Z TSRA 2SM | 60 min | TPA 1742-2053Z / MCO 1810-2053Z | no | none (0.02) | TPA ISM MCO ORL TIX | none | 4.12 GB, 3 parts |
| 3 | 2026-06-24 | 13.75 | 2026Z +TSRA 3/4SM (4:26 p.m.) | 60 min | TPA none / MCO 1805-1853Z | no | E→W (−0.83) | ISM MCO ORL TIX MLB | BOW 60 min | 4.15 GB, 3 parts |
| 4 | 2026-09-11 | 13.52 | 2119Z TSRA BR 2SM (5:19 p.m.) | 16 min | TPA 2205-2253Z / MCO 1937-2053Z | no (TIX TS) | none (−0.54) | TIX | none | 4.20 GB, 3 parts |
| 5 | 2026-09-03 | 13.08 | 2150Z +TSRA 1SM (5:50 p.m.) | 5 min | TPA 2108-2153Z / MCO none | no (ISM VCTS) | E→W (−0.80) | TIX | none | not checked |
| 6 | 2025-09-06 | 13.05 | 1910Z +RA 2SM, 1933Z TSRA (3:10 p.m.) | 23 min | TPA 2130Z / MCO 2122-2153Z | yes | none (0.07) | none | **BOW 275 min** | 3.25 GB, 2 parts |

### Chosen day, 2026-06-18: key METARs (raw IEM text, trimmed)

| Station | Timeline |
|---|---|
| all | 17:47-17:56Z (about 1:50 p.m.): every station 7-10SM, no ceiling below 7,000 ft, no TS. E.g. `KLAL 181750Z 15007G17KT 10SM SCT050 SCT065 35/24 A3003` |
| KLAL | `181830Z 27035G49KT 2SM +TSRA OVC050` → `181850Z 10009G21KT 10SM FEW 005 OVC060` → `181950Z 10SM SKC` → `182150Z 10SM VCTS FEW046 SCT060 BKN070` |
| KBOW | `181835Z AUTO ... 10SM VCTS CLR` · `181855Z ... 10SM VCTS FEW055` · `181915Z` 10SM, no TS |
| KGIF | `181853Z AUTO ... 10SM VCTS FEW055` · `181915Z` 10SM BKN060 |
| KTPA | `181853Z 19015KT 10SM TS SCT035CB BKN250 ... TSB50` · `181924Z ... TSE23 CB DSNT NE-E` |
| KISM | `182223Z 9SM VCTS -RA ... TSB17` · `182231Z 1 3/4SM +TSRA BKN065` · `182250Z 10SM VCTS -RA BKN009` · `182256Z 8SM VCTS +RA BKN009` · `182352Z ... TSE46` |
| KMCO | `182253Z 10SM FEW055CB ... RMK CB SW MOV N` · `182328Z 10SM -TSRA SCT0375CB` · `182353Z 10SM -TSRA ... TS OHD W-NW` |
| KORL | `182329Z 10SM VCTS FEW024 BKN060` |
| KMLB, KTIX | quiet in the window |

Data quality on the day: no station would be `NO_DATA` in the window. All 190 rows from 12Z to 04Z have visibility and sky. KTIX has a 3 h gap after 00:47Z on 06-19, which is outside the window.

## Decision

**Demo day: Thursday 18 June 2026, replay 17:00Z-24:00Z (1-8 p.m. EDT).** The fixture `data/fixtures/demo-day/metar.csv` holds all 9 stations from 12Z on 06-18 to 04Z on 06-19 (190 rows, 21 KB, raw IEM columns `station,valid,lon,lat,metar`).

Why: it is the only top candidate that (a) is fully VFR across the corridor shortly before the storm, (b) has KLAL go red first while TPA and Orlando are still green, (c) moves west to east along I-4 (Lakeland 2:30 p.m., then Kissimmee 6:17-7:46 p.m. and Orlando 7:28 p.m.), and (d) never trips rule-2 `NO_DATA` by accident.

**Runner-up: 2025-09-06.** Its timing matches the written demo script exactly: everything VFR at 2:40 p.m., KLAL `+RA 2SM` at 19:10Z (3:10 p.m.) then TSRA, GIF `3/4SM TS` at 20:19Z, ORL `1/4SM +TSRA FG` at 20:56Z, MCO `+TSRA` at 21:32Z. But **KBOW's AUTO reports lack visibility in 23 of 26 reports from 16Z to 24Z**, e.g. `KBOW 061935Z AUTO 13017KT TS 26/25 A2997 RMK AO2 PWINO`. Under rule 2 that makes LAL-STX and ISM-STX red `NO_DATA` for about 4.5 h, so the ORL-TPA route starts red. KBOW's visibility was out from July to September 2025 (88%, 93% and 74% of its reports lack visibility or sky; under 1.5% in every other month), so 2025-07-05 and 2025-07-14 have the same problem. It becomes the better day only if a human decides how a borrowed station with missing visibility counts. That is a safety-rule question for the shared lane, not for this ADR. If neither day works, **2026-09-11** is the fallback with no NO_DATA problem: storm moving east to west, KMCO TS at 3:37 p.m., KLAL 2SM at 5:19 p.m., KTPA TS at 6:05 p.m.

**Traffic plan.**

1. **Primary: adsb.lol `globe_history_2026`**, release `v2026.06.18-planes-readsb-prod-0`. The two split tar parts must be concatenated (`cat *.tar.a? > day.tar`):
   - https://github.com/adsblol/globe_history_2026/releases/download/v2026.06.18-planes-readsb-prod-0/v2026.06.18-planes-readsb-prod-0.tar.aa (2,000,000,000 B)
   - https://github.com/adsblol/globe_history_2026/releases/download/v2026.06.18-planes-readsb-prod-0/v2026.06.18-planes-readsb-prod-0.tar.ab (1,693,973,504 B)

   A release covers one UTC day, so 17Z-24Z is inside this one. Traffic after 00Z on 06-19 needs `v2026.06.19-planes-readsb-prod-0` (3.76 GB). This release was backfilled on 2026-06-20, together with 06-12 to 06-19 after a short 06-11 release. Its size is in line with the neighbouring days, but **coverage over central Florida is UNVERIFIED** until someone downloads it. The data lane should download it once, keep aircraft inside `27.5,-82.8,28.9,-80.4` from 17Z to 24Z, and store the clipped tracks in GCS `recordings/`. Do not commit the raw tar. License: ODbL, so show "© adsb.lol contributors, ODbL", and derived databases are share-alike.

   Checked for the top 3 plus the runner-up and fallback: all have a `prod-0` release, with sizes in the table above. 2025-09-06 is in `globe_history_2025`: `.tar.aa` 2,000,000,000 B + `.tar.ab` 1,249,428,480 B. The repos are `adsblol/globe_history_2025` and `adsblol/globe_history_2026`; a ranged GET of the first 256 KB confirmed the asset downloads and is a tar starting `./acas/`, `./LICENSE-ODbL.txt`.
2. **OpenSky:** not possible for June (1 h history; Trino needs research access).
3. **Fallback:** if the adsb.lol day has too little low-altitude traffic near the STX entry point, use our own recorder's traffic (running since M0, Nov 2026) and label it.

**What the screen must label**

- Replay banner: "REPLAY: weather of 18 Jun 2026 (IEM METAR archive)".
- Traffic source: "Traffic: adsb.lol globe_history, 18 Jun 2026, © adsb.lol contributors, ODbL".
- If the traffic comes from another day: **"traffic recorded <date>"** beside the traffic layer and in every traffic alert, and the weather and traffic dates shown separately.
- SIM air taxis keep `sim: true` and the SIM tag (rule 8).

## Owner decisions (2026-11-26)

- **Demo day: 2026-06-18** is accepted. The demo script in `docs/build-plan.md` must be re-timed to this day's storm (about 50 min earlier than written). The Lakeland red is a single 20-minute report, so rehearse with the slider set to land on it.
- **Rule 2 stays strict.** If **any** station assigned to a segment, borrowed ones included, is stale or missing visibility or sky fields, the segment is red `NO_DATA`. There is no "use the stations that report" relaxation. The M5 weather-model labels must follow the same rule (`core/thresholds.py` + `core/freshness.py`), never a copy inside the model code.

## Consequences

- **The demo script's clock moves about 50 minutes earlier.** The storm reaches Lakeland at 2:30 p.m., not 3:10 p.m. Step 3 becomes roughly "open SIM Tampa→Orlando at 1:40 p.m. → slider +1 h: Lakeland red → Suggest alternative: leave at 1:10 p.m." The exact times are for whoever edits the demo script (shared doc) to set.
- The KLAL storm is short: a single special at 18:30Z with 49 kt gusts and 2SM, then 10SM by 18:50Z. The live "red at Lakeland" moment is brief. The prediction model (+1 h slider) carries the story, and the TS_WITHIN_20 rule may keep Lakeland segments red longer through BOW/GIF VCTS (18:35-18:55Z) and TPA TS (18:53-19:23Z).
- KLAL's archived METARs carry **no remarks** (no `AO2`, `TSB`/`TSE` or `CB DSNT`). CB/TCU and TS start and end times for Lakeland come only from the body, so the data lane should not expect them.
- The parser repairs archive typos (`7 SM`, `10SMSM`, `<1/4SM`, `0VC002`, `BKN 005`, `TS-RA`) and keeps missing visibility and sky as `None`. Tests are in `services/api/tests/models/test_metar.py`.
- **Open question for the safety and rules owners:** how should a borrowed station (KBOW, KGIF) whose AUTO report has no visibility count? Today's rule 2 makes the segment red. KBOW lacks visibility or sky in 10.9% of all its reports, almost all from July to September 2025. That is the storm season the weather model (M5) must test on, so the model's features and labels for the STX stations must handle it, and the live system can hit the same outage.
