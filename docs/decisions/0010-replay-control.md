# 0010: Replay control, "Suggest alternative" and the decision report

- **Status:** accepted by the data lane 2026-11-27 (follows ADR 0001 and 0003); needs `safety-reviewer` (alternatives touch the decision path)
- **Date:** 2026-11-27
- **Lane / author:** data (M9 back-end wiring)

## Context
M9 adds a replay picker, "Suggest alternative", a one-page decision PDF and an Accuracy tab. Cloud Run is stateless (AGENTS.md section 10), the public API is read-only and never calls a feed (section 11), and only the worker runs cycles.

## Decision

### Replay control
- `POST /api/replay` validates the choice (speed 1..10 is the contract's, so 11 is 422; an unrecorded date is 422; a `start_at` outside the chosen UTC day is 422; `date: null` = live, 409 `live mode not configured` unless `SKYCHECK_SOURCE=live` or OpenSky credentials exist), then stores a `ReplayRequest` in the **CycleStore** next to the outage switches (`cycles/replay.json` locally and in GCS). Nothing is kept in memory.
- The worker reads it at the start of every cycle (`WorkerRuntime._refresh_selection`) and, when it changed, rebuilds its Source and Clock from `apply_selection(settings, selection)`. A newly chosen day starts at its first recording (or `start_at`); it does not resume the old clock. A cold instance builds from the stored selection too and resumes a replay of the same day from the latest result (`build_clock`).
- `POST /api/replay` pings the worker's `/internal/cycle` (best effort, OIDC token on Cloud Run) when `WORKER_URL` is set, so the new day shows at once. Without it, the next scheduled cycle applies it (at most 5 min).
- `GET /api/replay` is the REPLAY badge: the stored selection wins, else the latest cycle, else the environment. `now` is the latest cycle's `valid_at` plus the wall time since it was written times `speed`; for a chosen day the worker has not run yet it is the day's first recording. `available_dates` are the day folders under `data/fixtures/demo-day/recordings`, `data/fixtures/recordings` and `data/recordings`. `CycleResult.source` and `replay_date` always say what the data really is.
- **Infra note:** the API service account must be allowed to write `cycles/replay.json` (today it is `objectViewer` only). Either grant it `objectCreator`/`objectUser` on that one object path, or set `WORKER_URL` and move the write behind the worker.

### Suggest alternative
- The evaluator (`api/alternatives.py`) builds each candidate's timing with `core.timing.segment_timings` (the ORL-SPC alternate destination TIX flies `MCO-TIX` instead of `MCO-MLB`). Weather, feeds, freshness and prediction come from the cycle's own `status_at_eta` results, which the cycle already stores for now and +60/+120/+180 min (`statuses`, `horizons`). A segment flown between two samples takes the **worst** status of every sample from the one at or before its entry to the one at or after its exit; a segment that ends after +180 min is unknown, which is red (the model has no prediction beyond that anyway). Traffic re-runs `core.conflict.check_conflicts` for the candidate's own timings against the cycle's observed tracks.
- Why not call `status_at_eta` directly: it needs the raw METAR history, the hazard polygons that start later, and the model, which the API does not have (`CycleResult.raw` keeps only cited records). The samples carry the same decisions without new fields. They are coarse, never greener than the cycle at an in-between time (worst of the bracketing samples), and any failure raises, which `core.alternatives` counts as red.
- The route only proposes. No decision, no state change (rule 6).
- A decision may carry `alternative` only if it equals (departure time and destination) one of the options the API suggests **at that moment** (recomputed from the latest cycle); otherwise 422. Only `approve` may carry one (a hold or an override with an alternative is 422). The approve flow then uses the **alternative's** color (green), so a plain approve works even when the shown flight is red; the stored snapshot is still exactly what the dispatcher saw (the red/yellow flight), and the chosen alternative is in `Decision.request.alternative`.

### Decision report
- `GET /api/flights/{id}/report.pdf?decision_id=` renders only from the stored decision row (fpdf2, uncompressed, one page): prototype banner, SIM tag, flight, who/role/action/reason/confirmer/time (UTC and America/New_York), alternative, the briefing as shown (or the fact list on fallback), sources (fact source, observed time, raw_ref), the stored SHA-256, the recomputed SHA-256 and a "Recomputed hash matches: YES/NO" line. 404 for an unknown decision or one that belongs to another flight.

### Accuracy
- `GET /api/accuracy` serves `accuracy.load_report(settings.evals_dir)` (default `<repo>/evals/results`; the image copies `evals/results` to `/app/evals/results`). `*_min` values keep minutes (`unit: "min"`).

## Consequences
- Alternatives are conservative and only exist inside the 3 h horizon. On the stormy demo day at 18:30Z every red flight has none, which is the honest answer ("hold or decide manually").
- The SIM schedule is not rewritten when an alternative is approved: the flight keeps its scheduled time and the decision row records the chosen alternative.

## Addendum: safety-review fixes (2026-11-27)

- **An approved alternative is the flight.** `Flight.approved_alternative` (departure, destination, route, timings, status, per-segment colors, decision id) is set on the overlaid flight. Departure lock, `airborne`/`landed` and the "can no longer be decided" rule use the alternative's departure and timings. It is re-evaluated with `AlternativeEvaluator` on every served result; the flight's status is the worse of its own and the alternative's (so a no-longer-green alternative shows red), and the worker raises a `weather_change` alert from the alternative's own timings (`alerts.alternative_weather_change`).
- **The evaluation is evidence.** The decision's hashed snapshot carries `alternative` (the matched option and the per-segment colors the server computed, cycle id, time). The PDF prints it. Older snapshots still verify: the canonical JSON leaves out `alternative` and `flight.approved_alternative` when they are empty (`hashing.py`).
- **Re-verification.** A chosen alternative that is a valid candidate but no longer evaluates green is 409 `alternative_changed`; anything that is not a valid candidate or not currently suggested is 422.
- **Decision identity.** `flight_state` is keyed by `<sim day>:<flight id>:<HHMM departure>` (SIM ids repeat daily) and stores the decision's DATA time (`decided_data_at`, the snapshot's `valid_at`). A decision applies only when data time has reached it, so a replay restarted earlier on the same day does not inherit a rehearsal approval; a new decision replaces such a row. When the worker's clock goes back relative to the last result it also clears states decided later (`clear_states_after`). Decision rows are never touched. Migration 0003 deletes old flight-state rows (their keys cannot match).
- **PDF.** Always one page (long lists end in "... N more"; integrity block comes right after the decision). A tampered row renders with "Recomputed hash matches: NO - MISMATCH" (`get_decision(verify=False)`), never a 500.
- **Economy.** The worker is pinged only when the stored selection changed; a live cycle less than 60 s after the last live one is skipped (feed etiquette, OpenSky credits). Alternative option facts are `F-ALT-<flight>-<dep>-<dest>-<segment>` and come back in `AlternativesResponse.facts`.

## Addendum 2: run identity (replaces the data-time rule above)

- **Decisions belong to a run.** `CycleResult.run_id` (contract) names the run a result belongs to; `flight_state.run_id` stamps each decision. A decision applies only to the current run, so no data times are compared (the earlier sub-second rule is gone, as are `decided_data_at` and `clear_states_after`; a failed "clear" can no longer matter because stale rows simply never apply and are replaced by the next decision).
- A new run starts when the worker applies a replay selection, restarts with an explicit `SKYCHECK_REPLAY_START` (the clock restarts), or its clock goes back. A cold instance that RESUMES the same replay (no explicit start) or live continues the stored result's run (`runtime.continued_run`).
- **Approved alternative is read from the verified snapshot** (`snapshot.alternative.option` and its timings), never from the unhashed `decisions.alternative` column; a row whose column disagrees raises `SnapshotMismatch` (the flights routes answer 503, the PDF prints MISMATCH).
- **The departure lock follows the plan being decided.** A decision without an alternative is the ORIGINAL plan and is locked at the original departure; with an alternative it is the alternative (its candidate departure is always in the future). While an approved alternative has not left, Hold stays available after the original departure; approve/override do not.
- A failed re-evaluation of an approved alternative turns only its COLOR red; timings come from the evaluated snapshot, so it stays airborne/landed correctly.
- A valid candidate that is no longer among the suggestions (not green, or pushed out of the top two) is 409 `alternative_changed`.
- `/api/flights` `flight.status` is `worst(original status, alternative status)`; the card chip shows the alternative's own status (`approved_alternative.status`).
- Start-up refuses a database with missing columns (`SchemaOutOfDate`); upgrade with `alembic upgrade head` (see `infra/README.md`).
