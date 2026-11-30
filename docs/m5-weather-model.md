# M5 weather forecasting contribution

The training, evaluation and inference code is implemented. The first real-data
candidate **failed the release gate** and is unavailable to the normal loader.
This is a working research pipeline, not a completed M5 deployment. Worker/API
wiring, GCS publication and the frontend time slider remain separate handoffs.

The later [NOAA LAMP follow-up](m5-lamp-results.md) improves recall on a separately
declared matched test but still fails one horizon's release gate. It remains a
separate research branch, and does not replace this original checkpoint or
enable a forecast in the deployed application.

## What connects to the existing contribution

The design keeps a functional core behind small adapters. Offline training lives
in `models/weather/`; deployed code lives in `skycheck/ml/` and never imports
`models` or `scripts`. Both use the same parser and deterministic feature builder.
`models/common/metar.py` preserves the existing parser import as a compatibility
facade. The parser implementation now lives in `skycheck/ml/metar.py`.

```mermaid
flowchart LR
    H[IEM history] --> F[Shared as-of features]
    F --> T[Chronological training and calibration]
    T --> E[Persistence and climatology comparison]
    E --> A[Native artifact and release evidence]
    L[Live or replay station history] --> F
    A --> P[Validated runtime loader]
    F --> P
    P --> R[Existing max-severity weather rules]
    R --> S[SegmentStatus and prediction Fact]
    S --> B[M4 fact builder and checked Gemini summary]
    S --> UI[Code-owned green / yellow / red]
```

`evaluate_forecast_segment` requests a probability at `valid_at` (the segment ETA
or slider time), while checking observation age at `issue_at` (the cycle time).
It passes the result into the M2 rules. Missing predictions retain yellow
`NO_PREDICTION`; missing/stale observations or failed required feeds retain red
`NO_DATA`. A forecast cannot cancel observed danger or traffic warnings.

The separate M4 summary PR consumes the resulting status and facts. Gemini never
chooses the status. This branch does not change shared API or TypeScript schemas.

## Data, features and labels

The real run used **214,186 archived METAR rows**, nine corridor stations, from
2024-11-01 through 2026-10-31 UTC. Input CSV SHA-256:

`cb97d89a0c060004aa1ec36380cd9aea6febaa6d0f468c4245a3e6d54663b844`

The CSV and native model bundle remain ignored locally. Source and retrieval are
documented in [data-sources.md](data-sources.md#weather-history-iem-training-data-and-demo-day).
The small selected demo-day fixture is not used as the training archive.

`weather-features.v1` has **48 ordered features**: numeric lead minutes;
visibility and its less-than/greater-than flags; ceiling and reported-clear sky;
temperature, dewpoint and spread; wind/gust/direction; pressure; TS/VCTS/CB flags;
observation age; local hour/month cycles; 1 h and 3 h trends/recent storms;
available neighboring-station summaries; sensor coverage; and station indicators.
Optional missing sensors remain NaN for XGBoost. Essential missing or ambiguous
evidence prevents a prediction. No historical TAF archive was available, so TAF
features are deferred rather than synthesized.

Every feature source is at or before the issue time, including neighboring
stations and lagged observations. Conflicting duplicate timestamps create an
unknown barrier: the builder cannot silently reuse an earlier clean observation.
Unparsed suspicious weather/visibility/sky tokens, missing sky/visibility, stale
reports and disagreement between raw and structured observations are rejected.

Labels reuse the M2 observed-weather rules: visibility below 3 mi, ceiling below
1,000 ft, or station TS/VCTS. Station storms are evaluated at distance zero.
This label does not measure complete route-wide advisory or storm coverage.
The target is the latest usable observation at or before the target time, no
older than 90 min. For future leads it must also be **newer than the issue time**.
Unknown targets are excluded and counted, never labeled safe. Visibility bounds
remain bounds: `M3SM` establishes below-minimum visibility; `P2SM` or `M5SM` alone
cannot establish which side of 3 mi the value falls on. `P6SM` establishes safe
visibility, subject to the other required weather fields.

Observation timestamps only approximate historical availability: the archive
does not contain audited receipt timestamps. A report timestamp before issue
time is not proof it had already reached a live dispatcher.

## Training and evaluation protocol

The hourly issue grid uses UTC. All partition ends are exclusive:

| Partition | UTC interval | Scored examples |
|---|---|---:|
| Tree fitting | 2024-11-01 to 2025-11-01 | 285,194 |
| Calibration | 2025-11-01 to 2026-01-30 12:00 | 55,149 |
| Candidate selection | 2026-01-30 12:00 to 2026-05-01 | 54,198 |
| Final dated test | 2026-05-01 to 2026-11-01 | 154,733 |

Labels crossing a partition boundary are purged, including the actual target
observation timestamp. The full initial validation partition has 146,566 rows;
its calibration/selection subsets exclude zero-hour rows, with additional
boundary purging. Training includes 0, 60, 120 and 180 min.
**40 min is reserved from fitting and selection**, then tested as an intermediate
ETA. Runtime accepts finite fractional leads such as 40.5 min through 180 min.
The previously selected demo day, 2026-06-18, is excluded from test issue/valid days.

Three fixed XGBoost configurations are compared on later validation only.
Each is calibrated using logistic regression on clipped score logits from the
earlier calibration fold. Calibration is constrained to be monotone. Selection
first favors candidates within a 25% false-positive-rate cap, then lower
missed-danger rate, false alarms and Brier score. The operating comparator stays
the deployed strict **probability > 0.30**. The 25% cap is a prototype evaluation
policy labeled `TEAM DEMO SETTING`, not an aviation limit or proof of adequacy.

Baselines use the identical scored rows:

- **Persistence:** predict the current known below-limits label at the future ETA.
- **Climatology:** training-only event rate per station/lead, falling back to the
  training station rate for the held-out 40-minute lead and then the global rate.

The report includes confusion counts, recall, precision, F1, missed-danger rate
`FN/(TP+FN)`, false-alarm rate `FP/(FP+TN)`, false-discovery rate `FP/(TP+FP)`,
Brier score, ten reliability bins, ECE and Wilson 95% intervals. Undefined rates
are null. Results are broken down by horizon, station, station × horizon,
summer, and summer future forecasts. Zero-hour results are diagnostic and do
not establish forecasting ability. Wilson intervals describe individual rows;
overlapping horizons and weather episodes are correlated, so these intervals
do not establish independent-event or operational confidence.

## Actual result: rejected candidate

The future-only test contains **117,509 station/issue/lead examples**, including
**7,539 known dangerous examples**. These are forecast examples, not distinct
flights or independent storms. At the unchanged >0.30 threshold:

| Metric | Calibrated XGBoost | Persistence | Climatology |
|---|---:|---:|---:|
| Recall of danger | 24.42% | 33.35% | 0% |
| Missed danger | 75.58% | 66.65% | 100% |
| False-alarm rate | 2.05% | 4.49% | 0% |
| Brier score (lower is better) | 0.05241 | 0.08478 | 0.06020 |

XGBoost caught 1,841 dangerous examples and missed 5,698, with 2,258 false
alarms. Better Brier score and fewer false alarms do not compensate for worse
missed danger. Its missed-danger rate is also worse than persistence separately
at 60, 120 and 180 min. Consequently `release_gate.approved` is **false** and
`load_weather_model(...)` returns `None` for this actual saved bundle.

The gate requires real-data provenance, strictly better aggregate future
missed-danger rate than persistence, no worse missed danger at each tested
future horizon, false-alarm caps, Brier no worse than climatology, and safe and
dangerous summer forecast labels. Synthetic fixtures cannot earn approval.

See [weather.json](../evals/results/weather.json) for the full dated report and
[weather_reevaluated.json](../evals/results/weather_reevaluated.json) for a second
native-artifact evaluation that exactly reproduced its metrics and release gate
without retraining. A successful evaluation command means the experiment ran;
it does **not** mean the candidate passed the release policy.

The 40-minute test has only 8,235 examples, including 1,396 dangerous examples,
versus 36,384 / 2,040 at 60 min. Requiring a new report selects frequent-report
and storm/SPECI periods unevenly. Coverage denominators and exclusions are
reported by station/lead; these results do not validate every airport equally.
Unknown-current, unknown-target and no-new-report exclusions are visible too.
The quality field `ambiguous_visibility_rows` includes missing visibility as
well as unresolved censoring; it is not a count of censoring alone.

A provisional uncalibrated run was inspected while validating the pipeline.
Parser/censoring and calibration fixes superseded it. This is **not a pristine
blind holdout**. The fixed candidate grid, time cutoffs and operating threshold
were retained; they were not retuned to make this final result pass. Further
model improvement needs validation-driven work and a fresh, untouched test
period before a stronger quality claim.

## Artifacts and inference

The versioned local bundle contains native XGBoost JSON, `metadata.json` and a
hash-bound `evaluation.json`; it never loads pickle. Metadata records the feature
order/version, model/data/evaluation hashes, UTC cutoffs, seed, XGBoost version,
calibration parameters and release approval. The normal loader verifies safe
basenames, resolved paths, size limits, hashes, objective, feature order and
runtime version, then requires matching approved real-data release evidence.
Hashes establish consistency, not an author signature: deployment must use a
controlled artifact store. The rejected research bundle has not been uploaded
to GCS or enabled in the worker.

Inference checks station identity, feature shape, essential finite values,
observation/source age, issue/ETA order, supported horizon and calibration
cutoff. A model calibrated after the requested issue time is unavailable for
that historical prediction. Tree failures or invalid outputs return no
prediction. Calibration is applied before prediction facts are emitted.

All assigned stations must succeed. Segment aggregation is
`min(1, sum(station probabilities))`, a conservative union bound. It is **not a
calibrated segment-event probability**, and the station evaluation does not
validate it as one. The fact records that distinction. A reported main driver
comes from positive tree feature contributions grouped into visibility,
ceiling or storm features; it is an attribution, not a causal guarantee.
Unknown attribution stays unknown. Facts carry the lead, valid time, model/data
hashes, feature version and calibration parameters for the existing fact builder.

## Reproduce

From the repository root, using the existing archive or the existing history
download script (which also fetches PIREPs):

```powershell
uv sync --project services/api --frozen
uv run --project services/api python scripts/fetch_history.py
uv run --project services/api python -m models.weather.train --data-kind real_iem
uv run --project services/api python -m models.weather.evaluate
```

Training writes `models/artifacts/weather-v1/` and `evals/results/weather.json`.
Evaluation verifies the saved report and archive hashes, rebuilds the same test
cohort, and scores the saved native model without fitting or model selection.
It exits nonzero if metrics or the release gate fail to reproduce. Re-fetching
a corrected upstream archive can change its hash and requires a new experiment.
The real run used NumPy 2.5.5, XGBoost 3.4.1, scikit-learn 1.9.1 and seed 2026;
the exact dependency graph is in `services/api/uv.lock`.

From `services/api`:

```powershell
uv run --with pytest-cov pytest -m "not network" --cov=skycheck.core --cov=skycheck.ml --cov-report=term-missing --cov-fail-under=90
uv run ruff check . ../../models ../../scripts
uv run ruff format --check . ../../models ../../scripts
uv run mypy skycheck ../../models/weather
```

From `apps/web`, run `pnpm test`, `pnpm lint` and `pnpm typecheck`.
Tests include independent imperfect confusion matrices, Hypothesis properties,
leakage and boundary purging, raw/structured inconsistencies, censored/unknown
labels, calibration folds, corrupt artifacts, native inference at 40/40.5 min,
rule monotonicity, missing model/feed fallbacks and a tiny actual-parser/native
training/export/re-evaluation flow. Final verification is recorded below.

## Handoff and remaining work

1. **MODELS:** improve recall using validation data, then evaluate on a fresh
   untouched period. The current candidate must remain rejected.
2. **DATA:** build/re-age `FeatureBuilder` history at each cycle; pass complete
   freshness/hazard evidence and the flight's actual segment ETA into
   `evaluate_forecast_segment`; persist its status and prediction fact in the
   existing cycle. Preserve synthetic flags where appropriate.
3. **DATA:** fix current-observation visibility bounds through ingestion and
   `StationObs`. The existing ingestion parser strips M/P prefixes to a scalar;
   M5's historical feature safeguards do not correct that upstream color path.
   Preserve the bounds in a coordinated contract change or conservatively mark
   ambiguous evidence unusable. Do not claim full ingestion safety from these tests.
4. **DATA/infra:** publish only an approved versioned bundle to controlled GCS
   storage, materialize it for the loader and wire worker configuration. This
   contribution creates no cloud resources.
5. **FE:** connect the slider and segment detail to code-generated ETA statuses
   and facts. Label segment union bounds accurately. Whole-flight timing and
   user-visible end-to-end tests remain to be completed with those integrations.

## Verification checkpoint (2026-11-29)

- Full offline backend: **870 passed, 1 skipped, 2 network tests deselected**.
  The skip is the optional integration module requiring the separate M4 branch.
- Core and ML line coverage: **96.34%** combined; core alone remains **98.42%**.
  Feature builder 98%, native model runtime 93%, ETA rules adapter 100%.
- After the final re-evaluation integrity fix, all **35 training/evaluation tests
  passed** again, including report/archive tampering and native reproduction.
- Frontend: **31 passed**; lint and typecheck passed. No frontend behavior changed.
- Ruff lint/format and strict mypy passed. Real-data native re-evaluation exactly
  reproduced the saved metrics and rejected release gate, without retraining.
- Independent review identified and verified fixes to lead handling, essential
  features, censoring, chronological calibration and artifact evidence. Engineering
  verdict: **PASS**, with no remaining blocking findings. Model release verdict:
  **FAIL**. The review does not approve deployment of this candidate.
