# 0009: Straight-line traffic prediction and CPA conflict check

- **Status:** proposed (safety review round 1 BLOCK fixed; re-review needed)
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
- **CPA search:** both paths sampled every 1 s over [max(now, last observation), now+10] min
  while the SIM flight is airborne. The scan starts at `now`, not now+2: a crossing at +1 min,
  or traffic already in the zone and moving away, is caught. The 2 min lookahead only sets the
  published predicted points. SIM legs are straight lines between waypoints at constant speed and altitude
  (linear interpolation of lat/lon; fine for corridor-length legs). Reported: worst severity
  in the window, `t_first` (minutes of warning = t_first - now), and the closest sample at that
  severity (`t_cpa`, horizontal mi, vertical ft).
- **SIM altitude:** cruise altitude is only trusted mid-route. Within `ENTRY_EXIT_RADIUS`
  (3 mi) of the SIM's first or last waypoint (climb-out, descent) the SIM altitude is treated
  as unknown: traffic from the ground up to cruise + allowance (near zone: + 2x) is vertically
  in zone. Chosen over a climb/descent band because we have no verified climb profile.
- **Unmeasurable samples are red:** a non-finite or out-of-range distance or altitude
  difference counts as in zone, never as no conflict.
- **Caller contract:** pass `max_age_s=thresholds.feed_max_age_s("traffic", source)`;
  `SimPath.departure_at` is the actual or approved departure, not the scheduled one.
- **Combining predictors:** `combine_predictions(straight, learned)` keeps, per
  (icao24, SIM flight), the worse severity; a pair seen by only one predictor is kept; ties
  keep the earlier warning. Property tests check it never lowers severity.
- All parameters are in `core/thresholds.py` with source TEAM DEMO SETTING.

## Consequences

- With 15 mph of velocity error assumed, the radius at 10 min is 2.6 mi, so the check is
  deliberately alarm-prone far ahead. Tune on the M7 eval (false alarms per hour).
- Wiring (cycle, `Alert`s, Seen button, `TRAFFIC_COVERAGE_GAP` for unpredictable tracks) is
  not done yet.
