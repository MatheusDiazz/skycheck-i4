# 0008: SIM flight count and the pre-M5 "status at ETA" rule

- **Status:** proposed (team review in the M3 lane PR)
- **Date:** 2026-12-02
- **Lane / author:** DATA

## Context

M3 needs a queue of simulated flights, sized from the FDOT plan's demand (p.39), whose
color is the worst segment color **at the flight's own ETAs**. There is no forecast before
M5, so a segment's color 40 minutes from now is not known.

## Decision

**Flight count.** The plan (p.39, PDF p.21) projects 220K to 1.4M AAM passenger trips in
2027, about 600 to 3,800 a day over the whole network. At an assumed 4 seats that is about
150 to 950 flights a day. That is far more than a dispatcher queue or a demo can show, and
the plan gives no per-route split. The demo day therefore has **40 flights between 06:00
and 21:00 local** (`DEMO_FLIGHTS_PER_DAY`, `TEAM DEMO SETTING`). Route weights follow the
plan's three largest 2027 volumes (Orlando-Space Coast, Orlando-Tampa, Orlando-SunTrax):
ORL-TPA 30, ORL-SPC 30, ORL-STX 25, TPA-STX 15. The seats-per-aircraft figure is ours, not
FDOT's. Speed is 120 to 200 mph in 5 mph steps and altitude 1,000 to 3,000 ft in 100 ft
steps (FDOT plan p.3).

**Determinism.** The seed is the America/New_York calendar day of the cycle time (SHA-256
of the date). Replaying a day always gives the same flights. Ids are `SIM-101` and up, in
departure order. Every flight is `sim: true`.

**Status at ETA, before M5.** `core/flight_status.flight_color` takes the worst color of
the segments the flight crosses, each judged with the **current** cycle's status for that
segment. This can never be greener than the segment is now (rule 3), keeps
`NO_PREDICTION` yellow, and a segment with no status, or two, is red (rule 2). The seam for
M5 is `p_below_at(segment_id, valid_at) -> float | None`, called at each leg's enter and
exit time; a probability can only raise the color (`worst`), and an invalid one is red
`NO_DATA`. **`None` is never neutral:** it adds a yellow `NO_PREDICTION` for that leg
(`rules.prediction_hits(None)`), so after M5 a future leg cannot inherit the current
status's green. A callback that raises makes the flight red. A flight whose timing or color computation raises is returned **red with no
timings**, never dropped. If the whole schedule cannot be built, `CycleResult.flights_error`
is set, and `GET /api/flights` answers 503 for **any** empty list (with or without
`flights_error`), never an empty 200. `load_routes` raises if consecutive legs of a route do
not connect. Route weights live in `thresholds.DEMO_ROUTE_WEIGHTS` (TEAM DEMO SETTING).

**Serving.** `GET /api/corridor`, `/api/flights` and `/api/flights/{id}` re-derive each
flight's color and state from the **re-aged** statuses (`serve_statuses`), so a dead worker
turns every flight red. A stored green is never trusted. State (`airborne`, `landed`) is
derived from the data time, but **only for an `approved` flight** (approved, airborne, landed).
`scheduled` and `held` never advance on their own (rule 6). Approved and held come with M4.

## Consequences

- Until M5 almost every flight is yellow at best (the segments are `NO_PREDICTION`).
- The ETA model is constant speed on great-circle legs, no climb, descent or wind.
- `tzdata` is now a dependency, so `ZoneInfo` works on slim images.
- `CycleResult` gained `flights` and `flights_error` (a `contract:` change; the OpenAPI
  file and `apps/web/src/api/types.ts` are regenerated).
