# 0009: Straight-line traffic prediction and CPA conflict check

- **Status:** proposed (needs `safety-reviewer`)
- **Date:** 2026-12-02
- **Lane / author:** DATA

## Context

M7 step 1: predict each traffic track 2-10 min ahead and find its closest point of
approach (CPA) to each SIM air taxi. This is in `core/conflict.py`: pure, no clock or I/O.
Step 2 (`ml/trajectory_model.py`) will be combined with it, and the more cautious one wins.

## Decision

- **Dead reckoning:** velocity (east/north, vertical rate) from the oldest to the newest of
  the last 3 observations. Position = newest point + velocity x time.
- **Cannot predict** (listed in `ConflictReport.unpredictable`, never "no conflict"): fewer
  than 2 points, last point older than `TRAFFIC_MAX_AGE` (360 s) or in the future,
  non-finite or out-of-range values, naive or out-of-order times, points less than 5 s apart,
  speed over 500 mph, vertical rate over 6000 ft/min. The caller must show a coverage gap.
- **Uncertainty:** radius = 0.1 mi + 0.25 mi/min x minutes since the last observation
  (linear, so an old observation starts wider). It is added to the lateral zone. The vertical
  zone grows 50 ft/min the same way. Unknown traffic altitude counts as in the vertical zone.
- **Zones:** `ALERT_LATERAL` 1 mi and `ALERT_VERTICAL` 500 ft (already in thresholds,
  TEAM DEMO SETTING). Red `TRAFFIC_IN_ZONE` inside the zone. Yellow `TRAFFIC_NEAR` inside
  2x the zone (`TRAFFIC_NEAR_FACTOR`, laterally and vertically).
- **Entry/exit weight:** when the SIM position is within 3 mi (`ENTRY_EXIT_RADIUS`) of a
  corridor entry/exit point, the lateral zone is 1.5x wider (`ENTRY_EXIT_WIDEN`), for both the
  red and the near zone. Points are passed in as (lon, lat) data.
- **CPA search:** both paths sampled every 1 s over [now+2, now+10] min while the SIM flight
  is airborne. SIM legs are straight lines between waypoints at constant speed and altitude
  (linear interpolation of lat/lon; fine for corridor-length legs). Reported: worst severity
  in the window, `t_first` (minutes of warning = t_first - now), and the closest sample at that
  severity (`t_cpa`, horizontal mi, vertical ft).
- **Combining predictors:** `combine_predictions(straight, learned)` keeps, per
  (icao24, SIM flight), the worse severity; a pair seen by only one predictor is kept; ties
  keep the earlier warning. Property tests check it never lowers severity.
- All parameters are in `core/thresholds.py` with source TEAM DEMO SETTING.

## Consequences

- With 15 mph of velocity error assumed, the radius at 10 min is 2.6 mi, so the check is
  deliberately alarm-prone far ahead. Tune on the M7 eval (false alarms per hour).
- Wiring (cycle, `Alert`s, Seen button, `TRAFFIC_COVERAGE_GAP` for unpredictable tracks) is
  not done yet.
