# 0005: How the cycle turns freshness and rules into segment statuses

- **Status:** proposed (team review on the PR)
- **Date:** 2026-12-01
- **Lane / author:** data

## Context
M2 has the cycle fill `CycleResult.statuses` from `core/freshness.py` (data lane) and
`core/rules.evaluate_segment` (models lane, ADR 0004). Safety rule 2 says a failed feed,
a stale or missing station, or a pipeline exception makes the segment red `NO_DATA`, and
that unknown never means green. Some inputs `evaluate_segment` asks for don't exist yet:
the weather model (M5), the thunderstorm-within-20-mi distance, and the traffic conflict
check (M6).

## Decision
1. **Weather feeds that gate every segment:** metar, taf, pirep, cwa and gairmet
   (`freshness.WEATHER_FEEDS`). If any one of them fails, is absent, or is older than
   `FEED_FETCH_MAX_AGE`, every segment gets red `NO_DATA`. This is conservative on
   purpose, because "a feed fails" means red. Airspace is static GeoJSON and colors
   nothing.
2. **Traffic is its own component** (`traffic_color`). If the feed is down or older than
   `TRAFFIC_MAX_AGE`, traffic is red `NO_DATA`. Until `core/conflict.py` exists, a fresh
   feed still gives **yellow `TRAFFIC_COVERAGE_GAP`**, "traffic conflict check not built
   yet (M6)", source `SkyCheck spec`. It lives in `core/freshness.traffic_hits`. Nobody has checked the zone, so traffic is not
   assumed clear. `TRAFFIC_COVERAGE_GAP` is already in the `RuleId` literal in `contracts.py` (it isn't in the AGENTS.md §4 list), so the contract does not change.
3. **Hazard proximity is not wired yet:** `hazards_checked=False`. `rules.proximity_hits`
   then adds red `NO_DATA` ("weather hazard proximity has not been checked"). Until the
   TS-within-20 criterion lands (METAR present weather + CWA + G-AIRMET through
   `core/geo.py`), **every segment is red**. That is correct under rule 2 and it is
   intentional.
4. **`p_below_limits=None`** until M5, so there is always a yellow `NO_PREDICTION` hit.
5. **A segment whose pipeline raises** (freshness, rules or contract re-validation) is
   built as red `NO_DATA`, with every assigned station in `missing_stations` and traffic
   red. The exception is logged, and the other segments are still evaluated.
6. **Freshness and rules both check the stations.** `missing_stations` is the union of
   the two. The final `SegmentStatus` is re-validated through the contract, which
   re-checks `color == worst(components, hits)`.
7. **Statuses get redder with age when served.** `GET /api/corridor` passes the stored
   statuses through `core/freshness.serve_statuses` with the feeds re-aged by wall time
   (`cycle.reage`, the same as `/freshness`). If traffic is past 360 s (576 s in replay, ADR 0006), traffic goes red
   `NO_DATA`. If a weather feed is past 15 min, weather goes red `NO_DATA`. So a dead
   worker turns the map red instead of freezing its last colors. Each station's METAR is
   also re-judged at `valid_at + (wall_now - written_at)`, so one that crosses 90 min
   between cycles turns its segments red. A segment with no stored status, or with more
   than one, is served red `NO_DATA`. Serving can only add hits. If serving itself fails,
   `/api/corridor` answers 503, never the stored colors. The served segments come from
   the committed corridor (`data/corridor/stations.json`), so a segment missing from the
   stored result is red, not dropped.
8. **Live fetch times.** Feeds are fetched one after another, so a live fetch can be
   stamped a few seconds after the cycle's `now`. A time between `now` and the end of the
   fetches is dated `now` (slightly older, so cautious). A later time is still "from the
   future" and stale.

## Consequences
- The demo map is all red until TS-within-20 is wired, and at best yellow until M5 and
  M6. The UI must show the hit messages so a judge can see *why*.
- Replacing items 2–4 is local: pass `hazards_checked=True` and the distance, the model
  probability, and the conflict result to `evaluate_segment` in `cycle.segment_status`.
- The `TRAFFIC_COVERAGE_GAP` placeholder must be removed when M6 adds `conflict.py`.
