# Archived LAMP forecast experiment

The M5 follow-up tested whether archived NOAA Localized Aviation MOS Program
(LAMP) guidance improved SkyCheck's station-level XGBoost forecasts. The
candidate failed the release gate. It caught more dangerous examples overall
but missed the 60-minute persistence target.

The experiment used a matched observation-only comparison, chronological
calibration and selection, and a May–October 2024 holdout. At the existing
strictly greater than 0.30 threshold, the future-only cohort contained 117,325
station and forecast-time examples, including 5,970 dangerous examples.

| Metric | Observation-only XGBoost | LAMP-guided XGBoost | Persistence |
| --- | ---: | ---: | ---: |
| Future danger recall | 26.11% | 36.25% | 29.72% |
| Future false-alarm rate | 2.28% | 3.29% | 3.77% |
| 60-minute danger recall | — | 42.37% | 43.06% |

At 60 minutes, LAMP-guided XGBoost caught 105 cases that persistence missed.
Persistence caught 116 cases that the guided model missed. The 11-case net
deficit failed the per-horizon gate.

Across future leads, the guided model caught 696 of 4,196 dangerous examples
that developed after a known-safe observation (16.59%). It caught 1,468 of
1,774 examples where danger continued (82.75%). The next evaluation should
report onset and continuation separately alongside the per-lead persistence
baseline. The archive subset used four LAMP cycles per day with a 90-minute
assumed availability lag. These metrics describe station-level forecasts.

The [archived diagnostic report](../evals/results/weather_lamp_diagnostics.json)
records cohort counts and input hashes. The experiment code, full evaluation
and reproduction instructions are on the restored
`models/m5-forecast-improvement` branch at `0ec66a3`. The [weather model
ship policy](decisions/0007-weather-model-ship-policy.md) governs the demo.
