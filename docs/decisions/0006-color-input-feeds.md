# 0006: Only the feeds a color rule reads can blank the corridor (rule 2 scope)

- **Status:** accepted by the orchestrator 2026-11-27; **needs owner confirmation** (safety-rule scope)
- **Date:** 2026-11-27
- **Lane / author:** shared (cycle)

## Context
Safety rule 2 says "a feed fails → segment red NO_DATA". The M2 cycle first applied this to all five weather feeds. The demo-day replay pack (ADR 0003) found that **G-AIRMET has no public archive** for 2026-06-18, so under that reading the whole corridor would be red for the entire demo. G-AIRMET has no thunderstorm product (IFR, MT_OBSC, TURB, ICE, FZLVL, LLWS, SFC_WND), and no color rule reads G-AIRMET or TAF.

## Decision
`cycle.WEATHER_FEEDS` (the feeds whose failure makes every segment red NO_DATA) is the set of feeds a **color rule reads**: `metar`, `cwa` (TS polygons) and `pirep` (validated PIREPs, M8). TAF and G-AIRMET outages still show in the top bar ("Data stale or missing", red) but do not change segment colors.
- If the weather model (M5) needs TAF hints and TAF is down, the model returns no prediction, so the segment gets `NO_PREDICTION` and is at best yellow. It is never green.
- A test pins the set. A feed joins it the moment any rule reads it.

## Consequences
- The demo-day replay works with a real G-AIRMET outage shown honestly in the top bar.
- If the owner prefers the strict reading, revert the set and set the replay to skip G-AIRMET for archive dates, with an on-screen label.
