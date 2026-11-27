# Demo-day fixtures (2026-06-18)

- `metar.csv`: raw IEM METARs, 9 stations, 12Z-04Z (ADR 0001).
- `sources/`: committed IEM downloads the weather feeds are built from (TAF text per station, PIREPs clipped to the corridor, CWA shapefile zip). `taf_KORL.txt` is IEM's "not found" answer: KORL issues no TAF.
- `recordings/`: the replay pack, in the recorder's layout. Read it with `ReplaySource("data/fixtures/demo-day/recordings")`. Do not hand-edit it. Rebuild with `scripts/build_demo_day.py` (see `docs/data-sources.md`, "Demo-day replay pack", and ADR 0003).

Traffic is adsb.lol globe_history, © adsb.lol contributors, ODbL. G-AIRMET has no archive, so its snapshots are explicit failures.
