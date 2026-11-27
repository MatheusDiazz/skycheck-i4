# 0009: How the traffic eval stages close calls and counts false alarms

- **Status:** accepted by the models lane 2026-11-27
- **Date:** 2026-11-27
- **Lane / author:** models (M7 eval)

## Context
M7 asks for "3-5 replayed days with SIM taxis and staged close calls. Target: all staged close calls caught. Report the minutes of warning and false alarms per hour." Nothing in the spec says how a close call is staged, what "caught" means, or how a false alarm is judged. The eval must test the code that runs in the product, not a copy of it, and must not tune any alert threshold (`core/thresholds.py`, TEAM DEMO SETTING).

## Decision
- **Days.** Every recorded traffic day available, with nothing invented: the committed demo-day pack **2026-06-18** (adsb.lol, a 60 s snapshot cadence, 12Z-04Z) and the local OpenSky recorder days **2026-11-26** and **2026-11-27** (anonymous access, about 3.6 min between snapshots, with gaps). Local days are frozen at 2026-11-27T21:00Z, so reruns agree. That makes 3 days, so the demo day is not split. Each day is the SIM day window (12Z to 02Z next day). Minutes without usable traffic are counted as `cycles_traffic_down`; the product shows those minutes as red NO_DATA, and the eval scores nothing in them.
- **Code path.** Every minute, `cycle._traffic_layer` runs unchanged: `ReplaySource.fetch` + `traffic_history` → `build_tracks` (with the learned trajectory model) → `check_conflicts` (dead reckoning and learned, the more cautious one wins). The eval wraps the source only to add staged intruders to each recorded snapshot.
- **Staged close calls** (`services/api/evals/traffic_staged.py`). Each SIM day gets one intruder per geometry: head-on, crossing at 90°, overtaking (taxi speed + 70 mph), near an entry/exit point (≤ 1.5 mi), near a junction waypoint (ISM or LAL, ≤ 1 mi; these are segment junctions, not entry/exit points), and climbing (500 ft/min from ≤ 2,000 ft below). Each one passes 0.3-0.8 mi laterally and ≤ 300 ft vertically from the SIM taxi's scheduled position at a known time `t_event`. The offset is perpendicular to the relative velocity, so the designed miss is the closest point on a straight path. Fixes come every 10 s from `t_event` − 15 min with seeded noise (0.01 mi, 20 ft). The feed carries the newest fix at each snapshot, one per aircraft, exactly like real data. Placement is seeded (SHA-256 of the day). It needs ok traffic at every minute from `t_event` − 13 min, and keeps calls ≥ 20 min apart per flight and ≥ 4 min apart overall. On a thinly recorded day with fewer than 5 calls, more calls are added on the covered flights, ≥ 5 min apart per flight. Every staged call is labeled `staged: true, sim: true`.
- **Caught** means an `in_zone` conflict for that (flight, intruder) pair at any cycle strictly before `t_event`. Warning = `t_event` − the first such cycle. Predictor attribution reads `Conflict.predictor`.
- **False alarms.** A new in-zone episode per (flight, icao24) on a real aircraft (the pair was not in zone at the previous evaluated minute, as `alerts.py` counts between cycles) is a false alarm when the aircraft's **recorded** path over the next 11 min, interpolated across fix gaps ≤ 300 s, never comes within ALERT_LATERAL (1 mi) and ALERT_VERTICAL (500 ft) of the taxi's scheduled path. Episodes that cannot be judged (the track ends before the predicted closest point, or the altitude is unknown) are counted separately and only enter `false_alarms_per_hour_upper`. Rates are per SIM-airborne hour (the sum of airborne SIM flights over ok minutes). "Near" advisories are counted the same way.

## Results (first run, 2026-11-27, `uv run python -m evals.run traffic`, about 2 min)
- **15 of 16 staged close calls caught (93.8%). The target of all was missed.** The missed call is 2026-11-26 `climbing` against SIM-131 at 1,500 ft, at 01:37:37Z (miss 0.42 mi / 12 ft). The intruder flew level at 400 ft until about 2.2 min before the pass. With 3.6 min between OpenSky snapshots, the climb shows in two fixes only inside the last 2 min, and the check never looks there (lookahead 2-10 min). It was "near" in 5 cycles and never in zone. The demo-day climbing call was caught by dead reckoning only, with 2.6 min of warning.
- Warning: min 2.6, median 9.6, max 11.6 min. Both predictors caught 5 calls, dead reckoning alone caught 10, and the learned model alone caught 0. On local days the learned model rarely runs, because it needs ≥ 3 fixes in 6 min.
- An in-zone alert ends a median of **1.6 min before the closest pass**, because the check starts 2 min ahead.
- False alarms: **10.7 per SIM-airborne hour** (upper bound 17.2). The demo day alone has 17.0 (upper bound 25.2). 8 real-aircraft episodes truly came within 1 mi / 500 ft of a scheduled taxi path. Near advisories: 60.6 per hour.

## Consequences
- The M7 criterion "all staged close calls caught" is **not met**, and the result says so (`targets_met: false`). No threshold was changed to make it pass. Changes for the shared/core owners to consider, each of which needs a safety review and then a rerun of this eval: (a) start the lookahead at 0 min (`TRAFFIC_LOOKAHEAD_MIN`), so the last 2 minutes before a pass stay covered and an alert does not vanish just before the closest point; (b) add a vertical uncertainty to dead reckoning (for example ± a typical climb rate × horizon), so a level aircraft below the taxi that starts to climb is caught earlier. Both raise false alarms, which are already high near TPA/MCO.
- The staged intruders fly ideal straight lines, so they flatter the predictors compared with real aircraft. The false-alarm rate is the more realistic number.
- The Accuracy tab reads `evals/results/traffic.json` through the generic mapper (`close_calls_caught`, `pct_close_calls_caught`, `false_alarms_per_hour` first).
- The local recorder days are not committed (raw data is git-ignored). To reproduce them, point `SKYCHECK_LOCAL_RECORDINGS` at the recorder root. Without them, only the demo day runs.

## Addendum: the check now starts at "now" (TRAFFIC_LOOKAHEAD_MIN = 0)

The first run caught 15/16 staged calls and showed that a caught call's in-zone alert ended a
median 1.6 min before the closest pass: the window started at now + 2 min, so the last 2 min
of a close call were never checked. `TRAFFIC_LOOKAHEAD_MIN` is now 0 (TEAM DEMO SETTING; the
spec's 2–10 min prediction plus now..2 min). It only adds checked times, so it can only make
traffic more cautious (rule 3). Re-run: **16/16 caught**, minimum warning 0.6 min, alert ends a
median 0.6 min before the pass; false alarms 10.7 → 12.6 per SIM-airborne hour (upper bound
19.1). The false-alarm rate near TPA and MCO is high and is shown on the Accuracy tab.
