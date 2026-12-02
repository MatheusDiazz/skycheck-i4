# M2 weather colors

See [the build plan](build-plan.md#m2-weather-colors-from-code-spec-step-2) for acceptance criteria and [AGENTS.md](../AGENTS.md) for local commands. Work in the current checkout.

## Ingestion and cycle
- **Start in:** `skycheck/ingest/aviationweather.py`, `skycheck/cycle.py`
- **Build:** `core/freshness.py`. A METAR older than 90 min, a missing station, or missing/`M` visibility or sky fields gives `NO_DATA` (red). One stale station on a segment makes the whole segment red.
- **Also:** the M0 and M1 review items in the build plan. The main one: `/api/corridor` serves every segment as red `NO_DATA` when the stored result is too old.
- **Then:** wire `rules.py` into the cycle so that `SegmentStatus.color` comes from code.

## Weather rules
- **Start in:** `skycheck/core/thresholds.py` (it exists already)
- **Build:** `core/rules.py`, which follows the README color table exactly. `combine()` takes the max severity, and every hit has a message like *"visibility 2 mi, minimum 3 mi"*. Also `core/geo.py` for "thunderstorm within 20 mi".
- **Also:** `Threshold.source` becomes a `Literal` of the allowed labels.
- **Tests:** one row per color-table case, including boundaries (exactly 3 mi, exactly 1,000 ft). A Hypothesis test that adding any AI hit never lowers severity.

## Web app
- **Start in:** `apps/web/src/components/CorridorMap.tsx`
- **Build:** color each segment from `GET /api/corridor`. Clicking a segment opens a **Segment detail** panel with the rules that fired, the raw reports (`GET /api/raw/{ref}`), the station list and a *borrowed station* flag for SunTrax. When there is no forecast yet, show "no forecast model yet".
- **Tests:** Vitest for the panel logic, and one Playwright test for clicking a segment.
- Types come from `pnpm gen:api`. Never hand-write them.
