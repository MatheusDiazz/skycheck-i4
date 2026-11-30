# Why the forecast fails, and the next options

The user authorized publication of the failed experiment for team review.
`models/m5-forecast-improvement` contains its source/report; the model is still
rejected and unavailable to the normal loader. Publishing it does not approve
deployment. This note records diagnostic evidence and proposed experiments,
not a new model or a changed acceptance policy.

## What the audit actually establishes

The new [diagnostic report](../evals/results/weather_lamp_diagnostics.json)
rebuilds the saved test cohort, verifies archive/model/report hashes and reproduces
the sealed metrics. It neither fits a model nor changes thresholds/release flags.
It evaluates station/issue/horizon examples, not independent flights or storms.

| Future cohort | Dangerous examples | Model catches | Recall |
|---|---:|---:|---:|
| All future examples | 5,970 | 2,164 | 36.25% |
| Danger continues from an already-dangerous issue state | 1,774 | 1,468 | 82.75% |
| Danger develops from a currently known-safe issue state | 4,196 | 696 | **16.59%** |

Predicting hazard onset is the central measured weakness. It does not follow
that every miss has one cause. The mutually exclusive target-cause labels give
storm priority, followed by low visibility, then low ceiling:

| Priority cause | Model recall | Persistence recall |
|---|---:|---:|
| Thunderstorm | 36.78% | 26.51% |
| Low visibility | 38.84% | 34.71% |
| Low ceiling | 33.55% | 36.33% |

The one-hour gate is a **net** deficit: 105 model-only catches versus 116
persistence-only catches. They are not simply 11 identical misses. KTPA and
KMLB lose detections while several inland stations gain; aggregate counts hide
those differences. Across all future leads, the model catches 696 examples
persistence misses, while persistence catches 306 the model misses.

Current observations already remain authoritative in the ETA rule adapter:
`weather_forecast.py` passes current observations with `data_at=issue_at`, and
`rules.evaluate_segment` max-combines their danger with the prediction. A low
forecast cannot clear current observed red. The diagnostic's current-danger OR
model proxy therefore catches 2,470/5,970 examples, with 5,758/111,355 false
alarms. That is **41.37% station screening recall**, not full route/flight/app
validation. It still misses the 3,500 onset examples missed by both methods.
Do not market existing rule protection as new forecast skill.

## What is limited, and what remains a hypothesis

So far the search has covered only three fixed XGBoost configurations, one
pooled model (including the easy zero-hour task), one global calibration mapping,
and the addition of archived LAMP features. It has not exhausted forecasting
strategies. Simply adding more tree configurations is not the clearest next step.

Calibration uses November-January, selection January-May, and qualification
May-November. The selected model's validation recall is 62.52% versus 36.25%
in the test period. This establishes a performance drop; it does not prove
seasonality alone caused it. Rolling warm-season diagnostics are needed.

Our IEM subset contains only 00/06/12/18 LAMP cycles, with a conservative
90-minute assumed availability lag. It does not test the full operational
product. NOAA's [LAMP overview](https://vlab.noaa.gov/web/mdl/lamp) describes
hourly guidance and much more frequent ceiling/visibility updates; the
[product key](https://vlab.noaa.gov/web/mdl/lamp-card-2.7.0) describes sub-hourly
products. Fresher data could help onset, but we have not measured that benefit.

## Options, in priority order

1. **A persistence-aware, lead-specific calibrated blend.** Train a small
   stacker on model score, current-danger state, lead and their interactions.
   Learn the short-horizon reliance on observations rather than manually
   inflating probabilities. Fit/calibrate on chronological development folds,
   keeping test outcomes out. NOAA's [LAMP/HRRR methods paper](https://www.weather.gov/media/mdl/pub/lamp_hrrr_ams_new_orleans_1_6_16_final.pdf)
   explains why very short-range forecasts must rely strongly on current
   observations to compete with persistence. This is the lowest-complexity next
   candidate using our existing data. It may repair continuation losses, but
   onset improvement must be measured separately.
2. **Separate future hazards and horizons.** Exclude zero-hour examples from
   forecast fitting. Compare visibility, ceiling and storm models, with
   lead-specific calibration and rolling validation including warm-season
   periods. This directly tests the pooled-model/calibration hypothesis.
   All individual and combined probabilities need evaluation; adding component
   probabilities is an upper bound, not automatically a calibrated joint risk.
3. **Professional-guidance baselines and fresher inputs.** First measure raw
   LAMP categorical ceiling/visibility warning skill. Then obtain the fuller
   hourly/sub-hourly forecasts and historical TAFs where available, retaining
   issuance/receipt provenance. A category is not a probability, and TAF
   `TEMPO`/`PROB30` groups require their actual time/coverage semantics. NOAA's
   [TAF reference](https://aviationweather.gov/help/data/) describes those groups.
4. **Radar/lightning for onset.** If developing storms account for the remaining
   onset misses, add nearby storm position, motion and recent radar/lightning
   changes. NOAA's [MRMS product table](https://www.nssl.noaa.gov/projects/mrms/operational/tables.php)
   documents rapid-update radar/lightning products. Archive handling, geospatial
   features and route proximity make this more work than the first two options.

Large pretrained global models are another research path, but not the quickest
substitute for local one-hour aviation guidance. For example,
[GraphCast](https://deepmind.google/research/publications/22598/) forecasts global
atmospheric fields at six-hour intervals on a 0.25-degree grid. Using it here
would still require local downscaling, appropriate aviation targets and
calibration. We have not tested that approach and do not claim it would fix this.

## What should count as working

Beating persistence by a few cases is insufficient if most dangerous events are
still missed. Before the next qualification, declare useful recall and false
alarm objectives for the prototype, including **onset recall**, lead/station
coverage, calibration, and actual rules-plus-forecast output. The existing
release gates remain unchanged in this branch.

I recommend testing options 1 and 2 on chronological development folds first,
with the existing false-alarm cap and strict separation of true probabilities
from alert policy. Then freeze the candidate and evaluate on a new untouched
period. The inspected 2024/2026 tests may diagnose errors, not certify a tuned
replacement. Do not remove the failing gate, force scores above 0.30, or retune
on the final test to produce a passing headline.

Reproduce the audit from the repository root with the existing archives:

```powershell
$guidance = Get-ChildItem data/raw/iem/lamp_K*_20221101_20241101.csv | Sort-Object Name | Select-Object -ExpandProperty FullName
uv run --project services/api python -m models.weather.diagnose --csv data/raw/iem/asos_metar_20221101_20241101.csv --artifact models/artifacts/weather-lamp-v1 --guidance $guidance --output evals/results/weather_lamp_diagnostics.json
```

Verification: full offline backend **924 passed, 1 optional M4 skip, 2 network
tests deselected** before the final persistence-reproduction guard. All **5
diagnostic tests passed** after that guard, including a test that parser drift
cannot silently alter the baseline. Ruff lint/format and strict mypy passed.
The actual diagnostic persistence metrics were also checked against the sealed
evaluation independently. No model fitting or release-policy changes occurred.
