# 0005: SIM flight schedule and flight colors at ETAs

- **Status:** accepted (data lane, M3), safety review needed
- **Date:** 2026-11-27
- **Lane / author:** data

## Context
M3 needs a queue of simulated flights (rule 8: every one is `sim: true`) whose color is the worst segment color **at the flight's own ETAs**, not now. The build plan says to size the day from the FDOT plan's demand (p. 39).

## Decision

**Size.** The p.39 table gives 2027 annual AAM passenger trips by county pair, as a low and a high scenario. We use the *high, all-purpose* figure for the pair behind each route (thousands per year): Hillsborough-Polk 215 (TPA-STX), Polk-Orange 229 (ORL-STX), ORL-TPA 215 (Hillsborough-Orange has no direct cell; it is capped by its smaller leg) and Orange-Brevard 38 (ORL-SPC). These are read from a layout-heavy table, so treat them as **approximate weights, not exact counts**. The real totals are 3 orders of magnitude too large for a screen (about 600 trips per day), so the day is scaled to `SIM_FLIGHTS_PER_DAY = 32` (TEAM DEMO SETTING) by largest-remainder split: ORL-TPA 10, ORL-STX 10, TPA-STX 10, ORL-SPC 2. Each route flies both directions (alternating). Departures run 12Z-02Z (8 a.m.-10 p.m. EDT) with a double hump (morning and late afternoon business peaks), on 5-minute marks. Speed is 120-200 mph (step 10) and altitude 1,000-3,000 ft (step 500), both FDOT p.3, validated again in `core/timing.py` and the contract.

**Determinism.** The seed is a SHA-256 of the date string (not Python's salted `hash()`); the same date and corridor data give the same flights. IDs are `SIM-101` onward in departure order. Which SIM day a time belongs to rolls over at 02:00Z.

**Demo pins.** On 2026-06-18 two Tampa-to-Orlando flights (route `ORL-TPA`, reversed) depart at 17:40Z (1:40 p.m. EDT) and 18:10Z, so the ADR 0001 demo script works. They count toward the route's quota.

**Direction.** `Flight.route_id` is the canonical route id (`ORL-TPA`) for both directions; the direction is in the order of `timings` (a reversed flight lists its segments backwards). A one-segment route (ORL-SPC) is ambiguous that way; if the UI needs the direction it needs a `direction` field (a `contract:` change, not made here).

**Timing.** `core/timing.py`: seconds = distance / cruise speed, rounded to whole seconds; distance is the haversine length of the committed segment polyline. There is **no** climb, descent or taxi allowance (a flight enters its first segment at departure). That keeps the math hand-checkable (30 mi at 150 mph = 12 min); any allowance would have to be added to `thresholds.py` as a TEAM DEMO SETTING.

**Colors at ETAs** (`cycle.status_at_eta`; flagged for safety review). The color is max(observation rules, CWA hazards, weather model) (ADR 0007), judged for the time the flight meets the segment. Observations persist: the latest METARs are assumed to hold. The model's `p_below_limits` is taken at lead = ETA - cycle now (0..180 min; earlier counts as now; later, or any model failure, is NO_PREDICTION, at best yellow) and the prediction hit cites `F-PRED-<segment>-<ETA minute>`. **Hazard policy** (changed after safety review): a CWA's `valid_to` is the product's expiry, not the end of the storm, so a flight is judged against every area in force **now** plus every area that **starts at or before the flight leaves the segment**. An area that expires before the ETA still counts (red stays red). **Freshness is judged at the cycle's `now`**, never at the future ETA: a later ETA can neither make fresh data stale nor stale data fresh. `rules.evaluate_segment` uses one `valid_at` for both, so it is called at `now` without hazards (station rules, NO_DATA, prediction) and again with the hazards at each moment above; every hit of those calls that is not an observation/prediction/freshness hit (`cycle.OBS_OR_PREDICTION_RULE_IDS`, pinned by a test) is merged, de-duplicated. These can only raise the color (rule 3; property test `test_eta_color_is_never_below_the_color_now`). G-AIRMET never colors (ADR 0006). A pipeline error (`rules.PIPELINE_ERROR`) in any call, or any exception, makes the flight's segments red NO_DATA. The same function gives the +60/+120/+180 min horizons (enter = exit = the horizon).

**Stale results.** `reage_result` turns every flight red NO_DATA when the worker result is too old, and also, for a still-fresh result, turns the segments (and the flights' statuses on them) whose station METAR has since passed 90 min red NO_DATA (age = age at the cycle + wall time since it was written).

**Traffic.** A traffic feed that failed or is older than `TRAFFIC_MAX_AGE` puts a red `NO_DATA` traffic hit on every segment and flight status. A healthy feed adds nothing until M6.

## Consequences
- The flight queue has a visible `state` of scheduled/airborne/landed; approved/held arrive with the decision store (M4).
- With the demo day's real weather the 17:40Z flight's colors depend on the CWA/METAR data in the replay pack; the pins only guarantee the flight exists.
- The demand weights should be rechecked against the PDF table by a human; they only set the route mix.
