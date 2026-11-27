# 0004: Thunderstorm-within-20-mi distance buffers for neighbour stations

- **Status:** accepted (orchestrator, from safety review of M2)
- **Date:** 2026-11-27
- **Lane / author:** shared (core)

## Context
The README color table makes a segment red for a "thunderstorm within 20 mi". A METAR does not say where the storm is, only that it is at the station (`TS`) or in its vicinity (`VCTS`). Measuring from the station position alone under-counts: a `+TSRA` at a station 22 mi from the segment can be a storm about 17 mi from it. The safety review blocked the first version, which buffered `VCTS` but not plain `TS`.

## Decision
A neighbour station's thunderstorm counts when the station is within `TS_RADIUS + buffer` of the segment line:
- `TS`: buffer `TS_AT_STATION_RADIUS` = 5 mi (FMH-1 "at the station" is within 5 SM).
- `VCTS`: buffer `VCTS_RADIUS` = 10 mi (FMH-1 vicinity is 5–10 SM).

ASOS/ALDARS uses 5 NM / 5–10 NM (about 5.75 / 11.5 SM). Both buffers are marked `FAA VFR/MVFR - CONFIRM` and the UI shows them as unconfirmed. Any TS or VCTS at a station **assigned** to the segment is always red. The message states the effective limit ("counted up to 25 mi"), and `RuleHit.threshold` carries it.

Also: every CWA area counts as a thunderstorm area, because the feed is requested with `hazard=ts`. A G-AIRMET has no thunderstorm product type, so only CWA polygons and METAR present weather feed `TS_WITHIN_20`.

## Consequences
The rule is more cautious, so a few more segments may turn red near storms. If FAA review confirms the ALDARS NM values, raise the buffers to 6 and 12 mi in `core/thresholds.py`.
