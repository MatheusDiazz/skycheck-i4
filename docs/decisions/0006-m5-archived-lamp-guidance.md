# 0006: Evaluate existing aviation guidance on an untouched matched cohort

- **Status:** engineering decision accepted locally; model release rejected
- **Date:** 2026-11-29
- **Lane / author:** MODELS assistance / Alec

The observation-only model underperformed persistence. Add existing NOAA LAMP
forecasts as optional training features, preserving raw category semantics and
using the same as-of transformation in training and runtime. Do not treat
lightning/convection probabilities as the project's combined danger probability.

Use a separately declared 2024 summer holdout, chronological calibration and
selection, and an identical-cohort observation-only ablation. Retain the original
grid, threshold and release criteria. Require improvement over the matched
ablation and passing evidence in the actually served guidance-available domain.
Without guidance, inference returns no prediction; no fallback is implicitly
qualified by an aggregate score. Artifact provenance binds guidance and cohort
hashes. Re-evaluation/qualification never refit.

The guided candidate improves future recall from 26.11% to 36.25%, but 60-minute
recall is 42.37% versus persistence's 43.06%. Initially keep it rejected and local,
per the user's condition to push only if successful. A subsequent explicit user
request authorizes publishing the failed research branch for review, while
retaining its rejected release status. Do not change the gate or tune on
this test. Archive availability and NOAA version-change caveats remain explicit.
See [protocol](../m5-guidance-experiment.md) and [results](../m5-lamp-results.md).
