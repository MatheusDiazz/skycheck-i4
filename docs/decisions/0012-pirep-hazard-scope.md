# 0012: Which validated PIREPs raise a segment (PIREP_MOD_PLUS scope)

- **Status:** proposed (needs human confirmation)
- **Date:** 2026-11-27
- **Lane / author:** llm-safety (llm-safety-engineer agent)

## Context
The build plan (M8) says: "A validated moderate-or-worse PIREP near a segment can raise it to yellow (team rule `PIREP_MOD_PLUS`, marked TEAM DEMO SETTING). It can never lower it." Safety rule 3 lets validated PIREPs only raise severity.

PIREPs give an intensity (light / moderate / severe / extreme) only for turbulence and icing. Thunderstorms (`/WX TS`), low-level wind shear (`/RM LLWS +/-15 KT`), low flight visibility (`/WX FV01SM`) and low cloud bases (`/SK OVC005`) carry no intensity word, so the reader's `severity` for them is always `unknown`. A strict "moderate or worse" reading would mean these reports could **never** raise a segment, even though they matter most at air-taxi altitudes (1,000-3,000 ft, FDOT plan p.3). The safety review flagged that `low_visibility` and `low_ceiling` were dead rules.

## Decision
A PIREP raises a segment to **yellow** (`PIREP_MOD_PLUS`) when all of these hold:

- the reader validated it, and neither the code heuristic nor the model suspects injection;
- the hazard is one of these, at the listed severity:
  - turbulence or icing: moderate, severe or extreme;
  - thunderstorm, wind shear, low visibility (under 3 SM) or low ceiling (BKN/OVC under 1,000 ft): any severity;
- it is at or below `PIREP_MAX_ALT` (5,000 ft). A missing altitude (FLDURD / FLDURC: reported during descent or climb, i.e. low) counts;
- it is no older than `PIREP_MAX_AGE` (60 min) and not from the future;
- it is within `PIREP_RADIUS` (20 mi) of the segment line.

The four thresholds are TEAM DEMO SETTING in `core/thresholds.py`. The reader's 3 SM and 1,000 ft cut-offs match `VIS_MIN` and `CEIL_MIN`. The hit is yellow only: a PIREP never makes red on its own, and never lowers anything (`rules.combine` = max).

Facts and hit messages come from validated fields only. The reported ident is quoted only when it is a corridor ident or in the corridor coordinates table; otherwise the position is described in code as "N mi from <nearest corridor waypoint>".

## Consequences
- More segments can turn yellow from PIREPs (more cautious; rule 3). In the summer-2025 IEM archive, the mock reader finds about 76 thunderstorm, 62 wind-shear, 32 low-visibility and 288 low-ceiling reports among 14,025, most of them far from the corridor or old at any given time.
- The UI shows the hit's `threshold_source` ("TEAM DEMO SETTING") and the PIREP reason.
- Humans should confirm the scope, especially that a validated low-ceiling or low-visibility PIREP alone should make a segment yellow.
