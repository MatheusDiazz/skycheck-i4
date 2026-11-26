# Fixtures

`recordings/2026-11-26/<feed>/<HHMMSS>Z.json.gz`: two real captures (about 07:56Z, 25 s apart) made
with `python -m skycheck.ingest.recorder --once`. About 64 KB. They are untouched recorder output,
so they exercise exactly the layout `ReplaySource` reads. Tests replay at `2026-11-26T08:00Z`.

Things the capture shows (kept on purpose, tests rely on them):
- KTIX has no METAR in the window (part-time station), so `fetch_station("metar", "KTIX")` is not ok.
- CWA was empty (no active advisories): a valid empty success.
- Traffic is thin because it was 3 a.m. local time.

Do not hand-edit these files. Capture new ones with the recorder.
