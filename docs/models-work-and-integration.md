# Matheus's tasks and the M2 handoff

Source: `docs/m2-start.md`, `docs/build-plan.md` and the `ml-engineer` lane guide.
Matheus owns the MODELS lane. Alec is taking the current M2 rules/geometry slice;
the later trained-model milestones are listed separately below.

| Milestone | Matheus's work | Connection to the LLM contribution | State in this contribution |
|---|---|---|---|
| M2 | Weather rules, threshold source labels, thunderstorm distance geometry, boundary/property tests | Produces the statuses and reasons that `build_facts` explains | Implemented as pure core functions; DATA integration remains |
| M5 | Train the weather below-limits model using historical METARs and features known at prediction time | Supplies `p_below_limits`; it becomes a prediction fact and can raise weather severity | Pipeline and local native artifact implemented; candidate fails release and stays disabled; worker/GCS integration pending |
| M5 | Time-based evaluation against persistence and climatology, including storm season | Supplies honest model-quality results for Accuracy and the demo | Real-data report and reproducible evaluation implemented: recall/missed danger, false alarms, Brier, reliability and station/lead coverage |
| M7 | Learned traffic trajectory prediction using recorded tracks, with uncertainty | Traffic/conflict evidence becomes briefing facts and may raise status | Future; compare with straight-line baseline and take the more cautious result |
| M7 | Replay close-call evaluations | Supports traffic Accuracy results and cited explanations | Future: close-call recall, warning lead time, false alarms per hour |
| M9/M10 | Reproducible model reports and demo hardening | Feeds the Accuracy tab and validates the end-to-end replay | Future integration and validation |

The historical METAR parser and demo-day screening already existed before this
work. The selected demo day is recorded in ADR 0001. Training an actual forecast
model requires the historical data, leakage-safe labels/features and a time split;
passing deterministic rules tests is not a model accuracy result.

The separate [M5 record](m5-weather-model.md) now documents the implemented
training/inference pipeline. The first calibrated candidate catches fewer
dangerous future examples than persistence (24.42% versus 33.35%) and is rejected
by the normal loader. The M2 completion notes below describe their original
checkpoint; they are not evidence that M5 or deployment is complete.

## Design pattern

This uses a **functional core with an imperative shell**. Ingestion, storage and
the cycle are the shell. The core performs no network requests, SDK calls, model
loading or wall-clock reads. Its small evaluators act as interchangeable policy
strategies, returning typed `RuleHit` evidence. A single max-severity reducer
combines them; adding a prediction or validated pilot-report hit cannot make an
existing warning less cautious.

```mermaid
flowchart LR
    D[DATA: feeds and freshness] --> R[Pure rule evaluators]
    G[Geometry: station points and advisory polygons] --> R
    M[M5: forecast probability] --> R
    R --> S[SegmentStatus and RuleHit reasons]
    S --> F[Existing LLM fact builder]
    F --> B[Gemini summary and checker]
    S --> C[Code-owned flight status]
    C --> UI[Frontend colors and icons]
    B --> UI
```

`observation_hits` checks usable visibility and ceiling, `prediction_hits` checks
the model probability, and `proximity_hits` checks a computed nearest storm
distance. `evaluate_segment` composes them with explicit traffic and freshness
evidence. It returns the existing shared contract, with no API schema changes.

## Exact rules and safe defaults

- Visibility below 3 mi is red; 3 through 5 mi is yellow; above 5 mi contributes
  no warning. Ceiling below 1,000 ft is red; 1,000 through 3,000 ft is yellow.
  Reported clear sky (`sky_reported=True`, `ceiling_ft=None`) is not missing data.
- Prediction probability strictly above 0.30 is yellow and strictly above 0.60
  is red. `None` gives yellow `NO_PREDICTION`; invalid probabilities give red
  `NO_DATA` as well. A prediction can never cancel an observed weather warning.
- Thunderstorm distance at or below 20 mi is red. A successfully checked empty
  hazard set is represented by `hazards_checked=True` and distance `None`.
  Unchecked coverage, invalid distances, or a TS-bearing METAR with no evaluated
  proximity produce red `NO_DATA`.
  The comparison has a conservative 0.000001 mi numerical allowance (about
  1.6 mm), labeled `TEAM DEMO SETTING`, so spherical arithmetic cannot turn an
  exactly-20-mile boundary into an apparent clear result. The physical 20 mi
  weather threshold is unchanged; this is not an operational uncertainty buffer.
- Every assigned station must have a usable METAR. Missing, conflicting,
  incomplete, invalid, future-skewed or older-than-90-minute observations produce
  red `NO_DATA`. Exactly 90 minutes is still within the configured limit.
- Traffic color must be supplied explicitly by code. The final color is the
  worst of weather, traffic and the code-created evidence hits.

Thresholds stay in `core/thresholds.py`, with a `ThresholdSource` Literal and
runtime checks for the five existing allowed labels. FAA category labels remain
`FAA VFR/MVFR - CONFIRM`; this contribution does not certify those thresholds.

## DATA integration boundary

DATA owns `core/freshness.py`, feed adapters, `cycle.py`, shared contracts, and
API re-aging. This contribution supplies a concrete pure interface:

```python
status = evaluate_segment(
    segment, latest_station_observations,
    valid_at=cycle.valid_at,
    data_at=cycle.valid_at,
    traffic_color=code_traffic_color,
    p_below_limits=None,  # until M5 has a validated prediction
    hazards_checked=all_required_hazard_feeds_processed_successfully,
    thunderstorm_distance_mi=nearest_storm_distance_or_none,
    freshness_hits=feed_and_station_no_data_hits,
)
```

Freshness adapters pass red `NO_DATA` hits. The rules boundary also checks METARs
defensively, so an omitted freshness result cannot silently create green. A feed
failure must be represented by a red freshness hit or unchecked hazard coverage;
an empty successful feed is a different state. DATA must calculate the nearest
distance from METAR TS station locations and the relevant CWA/G-AIRMET polygons
using the geometry helpers. Malformed geometry must become `NO_DATA`, not be
skipped as clear coverage.

For future flight ETAs, `valid_at` is the forecast/status time and `data_at` is
the current replay/cycle time used for data age. Re-age stored cycles before
calling. This module does not independently poll feeds or make stored data fresh.

The caller still handles pipeline exceptions by publishing red `NO_DATA` and
must wire the returned statuses into `CycleResult`. The existing M4 fact builder
can then consume those statuses, rules and prediction values unchanged. The
summary service attaches the flight's code status; Gemini never selects it.

## Geometry assumptions

GeoJSON coordinates are `(longitude, latitude)`. Distances use a documented
mean-radius sphere and minor great-circle edges. Point, Polygon and MultiPolygon
are supported, including holes and intersections. Polygon operations intentionally
reject ambiguous, self-crossing, large, polar or antimeridian inputs. This is a
prototype distance model, not ellipsoidal/survey accuracy; its spherical polygon
edges differ from [RFC 7946 section 3.1.1](https://www.rfc-editor.org/rfc/rfc7946#section-3.1.1)'s
linear longitude/latitude interpolation. Adapters
must retain that assumption when normalizing advisory geometry.

## Testing and scope

Tests cover every color-table boundary, invalid and missing inputs, per-station
outages, deterministic ordering, input immutability, and Hypothesis monotonicity
properties. Geometry tests cover known distances, segment endpoints/interiors,
polygon intersections/holes, invalid shapes and invariants. Coverage and final
verification results are recorded in the completion notes below.

The worker wiring, raw advisory interpretation, API/UI behavior, learned
trajectory model, live model evaluation and cloud deployment remain separate
tasks. M5 training/evaluation is now implemented as described above; its first
candidate is not qualified for release. The existing LLM PR remains separate.

### Completion notes (2026-11-28)

- Full offline backend: **533 passed, 1 skipped, 2 network tests deselected**.
  The skip is the optional integration module: M2 alone does not contain the
  separate M4 contribution. No network/API key was required.
- Cross-lane verification: a disposable combined M2+M4 checkout ran **6 tests**
  through actual rules -> CycleResult -> fact builder -> MockProvider -> checker
  -> frontend status payload. All passed: healthy green, low-visibility red,
  no-prediction yellow, and missing/stale/unchecked-hazard red fallbacks.
- Core coverage: **98.42%** overall (geometry 97%, rules 99%, thresholds 100%),
  above the required 90%. Hypothesis verifies severity monotonicity and geometry
  invariants; tests also verify no input mutation and stable ordering.
- Frontend: **31 tests passed**, lint and typecheck passed. Python Ruff
  lint/format and strict mypy passed. Independent safety review: **PASS**.
- Labeled M2 regression evaluation: **50/50** expected statuses matched
  (12 green, 11 yellow, 27 red). Red recall/precision **27/27**, false greens **0**,
  missing-prediction-as-green **0/5**. These are synthetic deterministic-policy
  results, not forecast/model accuracy. See `evals/results/weather_rules.json`.
- Two existing Windows test portability fixes from the LLM branch are included
  identically here: choose Git Bash for infrastructure dry-runs and normalize the
  recording-path assertion. They do not alter runtime behavior.

Reproduce from `services/api`:

```powershell
uv run --with pytest-cov pytest -m "not network" --cov=skycheck.core --cov-report=term-missing --cov-fail-under=90
uv run ruff check . ../../models ../../scripts
uv run ruff format --check .
uv run mypy skycheck
```

From the repository root, run
`uv run --project services/api python -m evals.weather_rules` for the dated
evaluation report. In a checkout containing both contributions, run
`uv run pytest tests/core/test_rules_llm_integration.py` from `services/api`.
