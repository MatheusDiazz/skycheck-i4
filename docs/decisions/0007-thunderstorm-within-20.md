# 0007: Thunderstorm within 20 mi from CWA areas and METAR TS stations

- **Status:** proposed (team review in the M2 lane PR)
- **Date:** 2026-12-02
- **Lane / author:** DATA

## Context

M2 asks for "thunderstorm within 20 mi" from METAR present weather plus CWA (`hazard=ts`)
and G-AIRMET polygons, measured by `core/geo.py`. Until now the cycle passed
`hazards_checked=False`, so every segment was red `NO_DATA` ("weather hazard proximity
has not been checked") even on a clear day.

`docs/data-sources.md` says that G-AIRMET has **no thunderstorm hazard**. Its hazards are
IFR, MT_OBSC, TURB-HI/LO, LLWS, SFC_WND, ICE, FZLVL and M_FZLVL. The CWA property names
are still UNVERIFIED, because no CWA was active when the feed was checked.

## Decision

- New pure module `core/hazards.py` returns the distance from the segment line to the
  nearest thunderstorm evidence. It never returns a color: `core/rules.proximity_hits`
  still owns `TS_WITHIN_20` (20 mi, SkyCheck spec).
- **CWA:** the worker requests `cwa?hazard=ts`, so **every** returned feature counts as a
  thunderstorm area. A feature's own `hazard` field is never used to drop it. A feature is
  skipped only when a parseable end time (`validTimeTo`, `validTimeEnd`, `expireTime`) is
  strictly before cycle time; with several end keys the latest one wins. An unknown or
  unparseable end time keeps the feature. Ingest keeps every feature object, even with
  null properties. A non-object entry fails the whole CWA feed, so it is never dropped.
- **METAR:** any corridor station whose present weather contains `TS` (including VCTS) is
  measured from its point to the segment line. Station points come from
  `data/corridor/waypoints.json`, where the waypoint ident is the ICAO id without the
  leading K. An assigned station's own TS stays red in `rules.py`, whatever the distance.
- **G-AIRMET** is not a thunderstorm source. If the G-AIRMET feed fails or goes stale, every
  segment still turns red `NO_DATA` through `core/freshness.py`.
- **The check fails closed.** Any of these makes the check incomplete, which adds a red
  `NO_DATA` ("thunderstorm check incomplete: …"):
  - the CWA feed failed;
  - the segment line is unknown;
  - a CWA feature cannot be parsed or measured;
  - a station reports TS but has no known location.

  A storm that was measured keeps its own `TS_WITHIN_20` reason next to that `NO_DATA`.
- A missing **non-assigned** station gives no thunderstorm evidence. It does not make other
  segments red. Assigned-station gaps are already `NO_DATA` (rule 2).

## Consequences

- A clear day with every feed fresh now shows yellow (`NO_PREDICTION`, until M5)
  instead of all-red.
- The 20 mi radius is measured to the segment centre line on a sphere (ADR 0004). It is not
  widened for VCTS (5–10 mi from the station). If the team wants that margin, it goes in
  `thresholds.py` as a TEAM DEMO SETTING.
- Once a real CWA is recorded, verify the CWA property names and update `_CWA_END_KEYS`.
