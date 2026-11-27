# 0008: Traffic is predicted only 2-10 minutes ahead, and is labeled with its own date

- **Status:** accepted by the data lane 2026-11-27 (follows ADR 0001, "Traffic plan")
- **Date:** 2026-11-27
- **Lane / author:** data (M6, with the M7 conflict wiring)

## Context
The traffic models look 2-10 minutes ahead (`TRAFFIC_LOOKAHEAD_MIN/MAX`). The time slider reaches +3 h. The demo replays weather of 18 Jun 2026 with adsb.lol traffic from the same day, but a fallback may use traffic recorded on another day.

## Decision
- **Tracks.** `CycleResult.traffic` holds real aircraft (`sim=false`) inside the corridor box, airborne, below `TRAFFIC_MAX_ALT_FT` (10,000 ft), at most `TRAFFIC_MAX_TRACKS` (300), nearest the corridor first. `positions` is the last 6 min of fixes from several snapshots (replay: earlier recordings; live: the current snapshot plus the previous result's positions, since the worker is stateless). `predicted` is, per time, the point with the larger radius of the learned model and dead reckoning (the learned one where it exists). Alerts use both predictors independently (`core/conflict.py`).
- **Slider.** At +1 h to +3 h the traffic layer shows "traffic prediction only at Now" and draws no real aircraft. Nothing invents positions. SIM taxis are drawn at their scheduled positions (the schedule is known, not predicted). Horizon statuses carry no conflict hits.
- **Date label.** `traffic_label` states where the traffic comes from and its date: "traffic recorded 18 Jun 2026 (adsb.lol globe_history, (c) adsb.lol contributors, ODbL)", "... (OpenSky Network)" for local recorder days, "OpenSky Network (live)". Traffic alerts append it when the traffic is a recording.
- **Feed health.** Down or older than `TRAFFIC_MAX_AGE`: red NO_DATA. Older than `TRAFFIC_GAP_AGE` (120 s, TEAM DEMO SETTING) but not stale: yellow `TRAFFIC_COVERAGE_GAP`. Only the age rule defines a gap; "too few aircraft" is not used because quiet hours are normal. If the conflict check itself throws, traffic is red NO_DATA on every segment.
- **Conflict facts** about a SIM taxi are marked `sim=true`.

## Consequences
The map never shows invented positions. A traffic date different from the weather date is always visible.
