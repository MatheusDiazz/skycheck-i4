# 0005: Share as-of features and gate weather artifacts on dated evidence

- **Status:** accepted for the local M5 engineering contribution; candidate rejected
- **Date:** 2026-11-29
- **Lane / author:** MODELS assistance / Alec

## Context

M5 needs a forecast at a flight's ETA and an honest comparison with persistence.
The historical archive has missing/ambiguous reports, no audited receipt times
and no historical TAF data. The runtime must not import offline training code.
Passing deterministic tests alone cannot establish model quality.

## Decision

Put the parser and deterministic as-of feature builder in `skycheck/ml/`, shared
by offline training and runtime. Preserve the old parser import through a facade.
Represent ambiguous weather as unknown and report exclusions. Fit on earlier
months, calibrate on the first validation fold, select on the later fold and
purge target timestamps crossing boundaries. Keep 40-minute examples out of
fitting/selection. Exclude the previously selected demo day from the test.

Keep the fixed operating comparator >0.30 and the declared candidate grid.
Report recall/missed danger, false positives, Brier and reliability, with counts
by station, lead, summer and coverage. Require improvement over persistence in
future missed danger before approving a real-data artifact. The 25% false-alarm
cap is an explicitly labeled prototype evaluation policy.

Export native XGBoost JSON plus hash-bound metadata/evaluation. Load approved
real-data evidence by default; explicit research mode is reserved for evaluating
rejected or synthetic candidates. Re-evaluation verifies report/data identity
and never refits. Inference validates essential features, source times and the
calibration cutoff. Missing/failing predictions remain `NO_PREDICTION`; current
observations and max-severity rules remain authoritative.

Use a union bound across assigned stations, explicitly labeled as such, until a
separately evaluated segment model exists. Attribution describes model feature
contributions and does not establish physical causation.

## Evidence and consequences

The calibrated real-data candidate catches 24.42% of 7,539 dangerous future
examples versus persistence's 33.35%. It fails the aggregate missed-danger gate
and 60/120/180-minute comparisons, so the normal loader rejects it. Brier and
false-alarm improvements do not override that failure. Its saved native artifact
reproduces the report, demonstrating engineering reproducibility, not release
qualification. See [the full M5 record](../m5-weather-model.md).

A provisional test run was inspected during implementation; this is not a blind
holdout. New quality claims require a fresh test period. Publication to GCS,
worker/API integration and frontend ETA behavior remain pending. No unsafe
candidate is enabled to satisfy a milestone checkbox.
