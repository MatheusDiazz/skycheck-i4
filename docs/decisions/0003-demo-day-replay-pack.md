# 0003: Demo-day replay pack (18 June 2026): reconstructed archives in the recorder's layout

- **Status:** proposed, 2026-11-27 (the G-AIRMET question needs an owner decision)
- **Date:** 2026-11-27
- **Lane / author:** data (data-engineer agent)

## Context

ADR 0001 chose 18 June 2026 for the demo, but nothing recorded that day: our recorder started in November and OpenSky keeps 1 h. The demo (M4 deployed in replay, M10 fully in replay) needs every feed for that day in a form `ReplaySource` can read, with the same parsers as live data.

## Decision

1. **Reconstruct, in the recorder's layout.** `data/fixtures/demo-day/recordings/<date>/<feed>/<HHMMSS>Z.json.gz` holds `RawFetch` JSON with payloads in the **live API formats** (AWC JSON for METAR/TAF, AWC GeoJSON for PIREP/CWA, OpenSky `states/all` for traffic). No change to `ReplaySource` or the parsers. The pack lives under `fixtures` because `data/recordings/` is git-ignored; point the replay at it with `ReplaySource("data/fixtures/demo-day/recordings")`.
2. **Causality.** A snapshot at t holds only what existed at t: METAR obs in (t-2 h, t], newest valid TAF issued <= t, PIREPs in [t-90 min, t], CWAs issued <= t and unexpired, traffic points <= t and at most 30 s old. A test checks that no record is newer than its snapshot. This deviates from "interpolate within +-30 s": interpolating needs the next point, which is in the future, so we use the latest real point instead.
3. **Traceable.** Every `url` starts with `archive:` and says where the data came from. The traffic URL contains "© adsb.lol contributors, ODbL" (the UI shows it; derived data is ODbL share-alike).
4. **No fabrication.** Where the archive has no data we write explicit failures, never an empty success. Where the archive affirmatively covers the date and nothing was in force (PIREP, CWA), an empty FeatureCollection is a real answer.
5. **Deterministic.** Fixed gzip mtime, sorted ordering, no wall clock. The IEM sources are committed in `data/fixtures/demo-day/sources/`, so the weather feeds rebuild byte-identically offline (tested). The traffic tracks (26 MB) are not committed; they rebuild from the adsb.lol tars.
6. **Format deviations.** (a) CWA property names are ours (`cwsu, seriesId, hazard, issueTime, validTimeFrom/To, top, rawCWA`); the live names are unverified and `parse_cwa` uses `issueTime`, which we provide. (b) TAF `fcsts` come from our own decoder of the raw text, not AWC's, and are best-effort (wind, visibility, weather, clouds, change groups); `rawTAF` is the real text. (c) METAR `fltCat` is omitted (derived, not in the archive). (d) PIREP `receiptTime` = observation time.

## Consequences and open question for the orchestrator (safety rule 2)

- **G-AIRMET is not archived anywhere we could find.** All 193 snapshots are failed, so the G-AIRMET `FeedStatus` is `ok=False` for the whole replay. If the cycle or rules treat a failed feed as `NO_DATA` for every segment, the whole corridor is red for the demo. Options for the owner: (1) make the segment color not depend on G-AIRMET (the product has no thunderstorm G-AIRMET hazard, per `docs/data-sources.md`; it only adds IFR/turbulence/icing context); (2) accept the red and rehearse around it; (3) author a clearly labeled synthetic "no G-AIRMET issued" snapshot. We did **not** do (3): it would be invented data, and the live parser treats an empty G-AIRMET as an outage anyway. Failing honestly is the default until the owner decides.
- KORL, KGIF and KBOW have no TAF at all (the stations issue none; not an archive gap).
- METAR snapshots start at 12:10Z (first archived report 12:09Z), so `first_snapshot_time` for the weather feeds is 12:10Z, not 12:00Z. The demo window (17:00Z-24:00Z) is unaffected.
- Traffic is real adsb.lol traffic of that day (mostly general aviation and airliners). 79 aircraft fly below 5,000 ft within 10 NM of the STX entry point during 17Z-24Z, at most 8 at one time, so SIM air taxis on LAL-STX meet real conflicts for the alert zone.
- Parser changes needed: **none**. Optional for other lanes: `ReplaySource` could take its location from a setting so the committed pack is the demo default.
