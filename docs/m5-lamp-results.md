# M5 follow-up: existing NOAA guidance improves recall but does not pass release

The first M5 candidate was an observation-only statistical model. XGBoost is
the learning algorithm, not a pretrained weather forecast. It had recent airport
reports and trends, but no radar, atmospheric model fields or professional
forecast guidance. Rare-event probability estimates at the fixed >0.30 warning
threshold caught too little danger. The tests exposed this instead of treating
high accuracy on mostly safe examples as success. This is a diagnosis of the
available evidence, not proof of a single cause of every miss.

There are existing models for this task. NOAA's [Localized Aviation MOS Program
(LAMP)](https://vlab.noaa.gov/web/mdl/lamp) forecasts aviation weather, including
ceiling and visibility. Its forecasts are available through the [IEM MOS
archive](https://mesonet.agron.iastate.edu/mos/). This contribution uses those
already-produced forecasts as inputs to the project's XGBoost model. It does not
train a global atmospheric model or download new LLM weights.

## Declared experiment and result

The [protocol](m5-guidance-experiment.md) was written before inspecting test
quality. The previous 2026 test was already inspected, so this experiment used
a separate untouched summer: train 2022-11-01 to 2023-11-01, chronological
calibration/selection through 2024-05-01, test through 2024-11-01. No candidate,
cutoff or threshold was changed after seeing these test results. The original
three-configuration grid and strict >0.30 operating comparator were retained.

The real inputs were 204,955 METAR rows and 926,721 archived LAMP forecast rows
covering all nine stations. The LAMP files total 102,977,888 bytes and remain
ignored with the raw archive and native model bundles. The guidance files are
hashed as a sorted manifest of basename and exact byte hash, independent of
their parent directory. Provenance:

- METAR SHA-256: `0a99c94c3b74a7a1f4795905181153fe5213eda537b9955b06e2221f4eee930f`
- Guidance manifest SHA-256: `64cdad22465793ae56d7b8feeea324dd3d32139451a91cd6eb2fbe8fed5a00ad`
- NumPy 2.5.5, XGBoost 3.4.1, scikit-learn 1.9.1; seed 2026.

Both candidates were evaluated on identical station/issue/target/label rows,
with an additional scored-cohort hash verified during qualification. Future-only
evaluation contains **117,325 examples**, including **5,970 dangerous examples**:

| Metric | Observation-only ablation | LAMP-guided XGBoost | Persistence |
|---|---:|---:|---:|
| Danger recall | 26.11% | 36.25% | 29.72% |
| Missed-danger rate | 73.89% | 63.75% | 70.28% |
| False-alarm rate | 2.28% | 3.29% | 3.77% |
| Brier score | 0.04272995 | 0.04272892 | 0.07157895 |

The guidance candidate detected 2,164 dangerous examples, missed 3,806 and
raised 3,665 false alarms. It catches 605 more dangerous examples than the
matched observation-only candidate. The Brier difference between the learned
candidates is tiny; it is not a substantial calibration improvement.

| Future lead | LAMP danger recall | Persistence recall |
|---|---:|---:|
| 40 min | 42.22% | 42.22% |
| 60 min | **42.37%** | **43.06%** |
| 120 min | 32.36% | 22.63% |
| 180 min | 29.27% | 13.52% |

**Release remains rejected.** At 60 minutes it detects 11 fewer dangerous
examples than persistence, violating the declared per-horizon gate. Passing the
aggregate and improving the matched ablation cannot override that failure.
The user subsequently requested publishing this failed experiment for review.
Its source/report are on `models/m5-forecast-improvement`; the model stays
disabled and no cloud artifact is published. Publishing the branch does not
change its failed qualification or enable inference in the worker.
The old 24.42% score used a different test period and is not the matched baseline.

The subsequent [failure audit and next options](m5-next-options.md) separates
hazard onset from continuation and clarifies that the 11-case deficit is a net
paired difference, rather than the complete set of disagreements.

The full report is [weather_lamp_experiment.json](../evals/results/weather_lamp_experiment.json).
It includes counts, reliability, summer metrics, station/lead coverage, available
and missing-guidance subgroups, the matched ablation and failed qualification.
Missing-guidance predictions in the offline comparison are diagnostic; runtime
returns no prediction in that subgroup. An all-row pass cannot qualify it.

## Implementation and safeguards

`skycheck/ml/weather_guidance.py` adds twelve features to the original 48:
guidance availability/age, ETA bracket offsets, and lower/upper forecast ceiling
category, visibility category, lightning probability and convection probability.
Both training and native inference use the same `GuidedFeatureBuilder`.
The dataset rebuilds guidance at each actual target time; replacing just the
lead field of a zero-hour guidance vector would use the wrong forecast.

The [NOAA card key](https://vlab.noaa.gov/web/mdl/lamp-card-2.6.0) defines ceiling
and visibility as ordinal categories. They are not feet or miles. LP1/CP1 are
probabilities of hourly lightning/convection events ending at the forecast
time, not point-METAR thunderstorm or joint below-limits probabilities. They
are model inputs, not substituted directly into `p_below_limits`.

The index chooses one latest eligible cycle, with same-cycle forecast brackets
at most one hour apart. It never revives an older clean forecast behind a
conflicting or unknown latest cycle. Invalid encodings, ambiguous duplicates,
future cycles, excessive age and unsupported horizons are rejected. Runtime
requires usable guidance; missing guidance returns `NO_PREDICTION` through the
existing adapter. Failed feeds still need DATA-owned red freshness evidence.

Metadata binds the guidance hash and exact 60-feature version/order. Normal
loading additionally requires sealed matched-ablation and served-subgroup
qualification evidence; a bare aggregate training pass cannot enable this model.
Qualification re-scores saved native artifacts, verifies input/report hashes,
checks scored-cohort identity and seals the resulting report/hash/release flag.
It performs no fitting or candidate selection.

## Important limits and remaining work

- IEM archives only 00/06/12/18 LAMP cycles, and its [parser truncates the nominal
  bulletin minutes](https://raw.githubusercontent.com/akrherz/pyIEM/main/src/pyiem/nws/products/mos.py).
  Stored runtime +90 minutes restores the nominal half hour and adds an allowance.
  This is an explicit retrospective availability assumption, not audited receipt.
- NOAA guidance changed versions during this archive period, including September
  2024. Historical performance does not establish unchanged performance for the
  current LAMP service. See [NOAA implementation notices](https://www.nco.ncep.noaa.gov/pmb/changes/).
- LAMP was available for 154,558 of 154,781 total test examples (including zero
  hour). Optional evidence stays in the training/all-row comparison, but the
  runtime fallback is not qualified to emit a probability when it is absent.
- Overlapping forecast examples are correlated. A historical holdout and the
  prototype's gates do not establish operational aviation safety.
- The next improvement should be developed on validation periods, addressing
  the one-hour weakness, then qualified on a newly untouched period. This test
  must not become a tuning loop. The current candidate stays rejected.
- Worker/API acquisition, frontend slider integration, GCS publication and the
  existing ingestion visibility-bounds handoff remain pending as documented in
  [the original M5 record](m5-weather-model.md).

## Reproduce

From the repository root:

```powershell
uv run --project services/api python -m models.weather.fetch_guidance --start 2022-11-01 --end 2024-11-01
$guidance = Get-ChildItem data/raw/iem/lamp_K*_20221101_20241101.csv | Sort-Object Name | Select-Object -ExpandProperty FullName
uv run --project services/api python -m models.weather.train --data-kind real_iem --fresh-observation-ablation --csv data/raw/iem/asos_metar_20221101_20241101.csv --output models/artifacts/weather-observation-ablation-2024 --report models/artifacts/weather-observation-ablation-2024/report.json
uv run --project services/api python -m models.weather.train --data-kind real_iem --fresh-guidance-experiment --csv data/raw/iem/asos_metar_20221101_20241101.csv --output models/artifacts/weather-lamp-v1 --report models/artifacts/weather-lamp-v1/report.json --guidance $guidance
uv run --project services/api python -m models.weather.qualify_guidance --csv data/raw/iem/asos_metar_20221101_20241101.csv --artifact models/artifacts/weather-lamp-v1 --ablation models/artifacts/weather-observation-ablation-2024 --guidance $guidance --report evals/results/weather_lamp_experiment.json
```

The ablation uses the same `TrainingConfig` dates and original candidate grid,
`model_version="weather-observation-ablation-2024"`, and `guidance=None`.
The METAR request uses the existing history script's endpoint/parameters with
start 2022-11-01 and exclusive end 2024-11-01; it is not the script's default
2024-2026 archive. Download URLs, rows and hashes are in ignored manifests.
Qualification exits **1** when the candidate fails; that is expected here.

## Verification checkpoint

- Full offline backend: **920 passed, 1 optional M4 integration skip, 2 network
  tests deselected**. Core/ML coverage **95.63%**, above the required 90%.
- Guidance, native pipeline and qualification subset: **50 passed**, also run
  independently by the safety reviewer. After adding an explicit runtime
  missing-guidance assertion, both native pipeline tests passed again.
- Frontend: **31 passed**, lint and typecheck passed. No frontend code changed.
- Ruff lint/format and strict mypy passed. No live service keys were required.
- Real native-artifact qualification re-scored both models without fitting,
  verified identical cohort hashes and sealed the report/evaluation hash.
  The available subgroup has 117,156 future examples; 169 future examples lack
  guidance. The 60-minute gate fails on all rows and on the available subgroup.
  Qualification exited 1 as intended; the normal loader was verified to reject
  the sealed candidate.
- The engineering review and model qualification are separate. The candidate
  remains rejected; these tests do not authorize model deployment. The user
  separately authorized pushing the failed experiment for team review.
- Independent final review: **engineering PASS, model release FAIL**. No blocking
  engineering findings remain. The reviewer independently verified the report
  hashes, matched cohort, default loader rejection and 11 additional one-hour
  dangerous misses (914 versus persistence's 903).
